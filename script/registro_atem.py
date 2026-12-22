"""Registro dell'ATEM per mtsrec: sola lettura in rete, UDP 9910.

Fa l'aggancio, conferma i pacchetti e scrive ogni comando che arriva con l'istante di arrivo
(perf_counter_ns, lo stesso orologio di Windows del registratore). Su disco va a blocchi, al più
ogni quarto di secondo: se la macchina si spegne il registro arriva fin quasi all'ultimo comando.
Non manda niente che cambi lo stato dell'ATEM. Protocollo di atem_rete.py (sezione 9.48).

Dalla beta 13 (sezione 9.100) i pacchetti si prendono solo in ordine, come fa atem-connection, la
libreria di Bitfocus Companion: l'ATEM legge una conferma come «ricevuto tutto fino a qui», quindi
confermare un pacchetto arrivato dopo un buco gli faceva credere arrivati anche quelli persi, e non
li rimandava più. Persi durante lo stato iniziale, se ne andava anche InCm e nessun taglio veniva
contato. Ora un pacchetto fuori ordine si scarta senza conferma e l'ATEM lo rimanda. Se durante una
registrazione l'ATEM tace 3 secondi il registro si riaggancia da capo, e lo annota.

Dalla beta 15 (sezione 9.107) registrando non si ferma più da solo: un errore di rete vale come un silenzio
(un ATEM spento a Windows risponde 10054, non tace), un file occupato si riscrive al giro dopo, un comando
storto si annota e si salta. Se lo stesso script viene ucciso il registratore lo rilancia, e lui continua il
registro e i tagli che trova invece di ricominciarli. La regola dei pacchetti sta in sessione_atem.py.

Dalla beta 12 tiene anche lo stato dal vivo per la pagina del registratore (sezione 9.93):
    --vivo FILE    programma, anteprima, mix e aux del M/E 1, riscritto a ogni cambio e ogni secondo
    --tagli FILE   i tagli e le dissolvenze dall'aggancio in poi, coi nomi delle sorgenti
Senza --uscita non scrive il registro grezzo: è l'ascolto da fermo, che dà il tally prima del REC,
e se l'ATEM tace per 5 secondi esce, così il registratore lo riaggancia da capo.

Lo lancia il registratore e lo ferma chiudendogli lo standard input.
Da solo:
    py -3.13 registro_atem.py --uscita atem.jsonl [--ip 192.168.10.240] [--secondi 60]
    py -3.13 registro_atem.py --vivo vivo.json --tagli tagli.json --modo 1080p25 [--secondi 60]
"""
import argparse, json, os, socket, struct, sys, threading, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))   # il Python del pacchetto non guarda la cartella dello script
from cadenza import Cadenza
from sessione_atem import PRESO, RIFIUTATO, SALUTATO, Ricevitore, aggancia
import sessione_atem

EVENTI = ("PrgI", "PrvI", "TrPs", "TlIn", "TlSr")
RIAGGANCIO = 3.0                # secondi di silenzio dopo cui, registrando, si aggancia da capo
ATTESA_PRGI = 4                 # fotogrammi entro cui, a mix finito, deve arrivare il PrgI: se no è stato annullato


def scrivi_subito(percorso, dati):
    """Il file intero o niente: la pagina non deve mai leggere mezzo JSON. False se qualcuno tiene aperto
    il file o il suo .tmp, per esempio un antivirus: si riprova al giro dopo."""
    tmp = percorso + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(dati, ensure_ascii=False, separators=(",", ":")))
        os.replace(tmp, percorso)
        return True
    except OSError:
        return False


class Diario:
    """atem.jsonl. Quello che il disco non prende resta in coda e si riscrive al giro dopo."""

    def __init__(self, percorso):
        self.ripresa = os.path.exists(percorso) and os.path.getsize(percorso) > 0
        self.f = open(percorso, "ab", buffering=0)
        self.coda, self.scaricato, self.errore = bytearray(), time.monotonic(), ""
        if self.ripresa:
            self.coda += b"\n"                  # il registro di prima può finire a metà di una riga

    def riga(self, **campi):
        self.coda += json.dumps(campi).encode("ascii") + b"\n"

    def scarica(self, forza=False):
        ora = time.monotonic()
        if not self.coda or (not forza and ora - self.scaricato < 0.25):
            return
        self.scaricato = ora
        try:
            n = self.f.write(self.coda)
            del self.coda[:n or 0]
            self.errore = ""
        except OSError as e:
            if not self.errore:
                print("ATEM log: cannot write to the drive:", e, flush=True)
            self.errore = f"cut log not written: {e.strerror or e}"


def durata_dichiarata(rimasti, cad):
    """La durata di una dissolvenza dai fotogrammi rimasti che l'ATEM scrive nel primo TrPs. Sopra i 30 al
    secondo l'ATEM conta un fotogramma su due, come nel Time: a 59,94 ne dichiara 29 per un mix di 60."""
    return (rimasti + 1) * (2 if cad.fps > 45 else 1)


def durata_mix(ns, periodo, dichiarata):
    """La durata vera, dal primo TrPs al PrgI che chiude il mix, più uno come nella regola della sezione 9.48.
    Vale anche per la leva a mano e per un mix troncato con un CUT. Entro due fotogrammi si tiene quella
    dichiarata: la differenza è solo il viaggio in rete dei due pacchetti."""
    vera = round(ns / periodo) + 1
    return dichiarata if abs(vera - dichiarata) <= 2 else max(vera, 1)


class Vivo:
    """Programma, anteprima, aux e tagli del M/E 1 come li manda l'ATEM. I tagli con la stessa regola di
    tagli_da_atem.py, ma solo dalla rete: il timecode X dell'ultimo Time, più 2 (sezione 9.93)."""

    def __init__(self, vivo, tagli, cad, ip):
        self.file_vivo, self.file_tagli, self.cad, self.ip = vivo, tagli, cad, ip
        self.periodo = 1e9 / cad.fps
        self.pgm = self.pvw = None          # quello che dice l'ATEM, per il tally
        self.programma = None               # quello che usa la regola dei tagli, come in tagli_da_atem.py
        self.prima_del_mix = None           # per tornare indietro se la transizione si annulla
        self.mix_da = 0                     # quando è cominciata, in perf_ns
        self.finito_da = None               # il TrPs a zero arrivato senza il suo PrgI: se non segue, è annullata
        self.mix, self.stile, self.pronto, self.muto = False, 0, False, False
        self.aux, self.nomi, self.tagli = {}, {}, []
        self.n_cut = self.n_mix = self.rev = 0
        self.pgm0 = None                    # il programma quando arriva lo stato iniziale: il primo pezzo della corsia
        self.tempo = None                   # (fotogramma, perf_ns) dell'ultimo Time senza eventi nel pacchetto
        self.scritto = self.scritti_tagli = 0.0
        self.cambiato = self.tagli_cambiati = True
        self.errore = ""

    def riprendi(self):
        """I tagli già scritti nella cartella, quando il registratore rilancia lo script a metà registrazione."""
        try:
            with open(self.file_tagli, encoding="utf-8") as f:
                j = json.load(f)
            self.tagli = list(j["tagli"])
            self.nomi = {int(k): v for k, v in j["nomi"].items()}
            self.rev, self.pgm0 = int(j["rev"]) + 1, j["pgm0"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return
        self.n_cut = sum(1 for x in self.tagli if x.get("tipo") == "cut")
        self.n_mix = len(self.tagli) - self.n_cut
        self.programma = self.tagli[-1]["s"] if self.tagli else self.pgm0
        self.pronto = self.programma is not None     # così un programma cambiato intanto conta come un taglio

    def _x(self, t, nel_pacchetto):
        if nel_pacchetto is not None:
            return nel_pacchetto - 1
        if self.tempo is None:
            return None
        x, t0 = self.tempo
        return x + int((t - t0) // self.periodo)

    def _taglio(self, tipo, durata, sorgente, t, nel_pacchetto):
        x = self._x(t, nel_pacchetto)
        # t: l'istante d'arrivo in µs. Serve alla pagina quando i file non portano il timecode dell'ATEM (sezione 9.108)
        self.tagli.append({"tc": None if x is None else (x + 2) % self.cad.giorno, "tipo": tipo, "d": durata, "s": sorgente, "t": t // 1000})
        if tipo == "cut":
            self.n_cut += 1
        else:
            self.n_mix += 1
        self.rev += 1
        self.tagli_cambiati = True

    def annulla_se_scaduto(self, t):
        """La transizione è finita e il PrgI non è arrivato: la leva è tornata indietro, in onda c'è la camera di prima."""
        if self.finito_da is None or (t is not None and t - self.finito_da <= ATTESA_PRGI * self.periodo):
            return
        self.mix, self.finito_da, self.programma = False, None, self.prima_del_mix
        if self.tagli and self.tagli[-1]["tipo"] == "mix":
            self.tagli.pop()
            self.n_mix -= 1
            self.rev += 1
            self.tagli_cambiati = True
        self.cambiato = True

    def pacchetto(self, comandi, t):
        """comandi: (nome, dati) di un pacchetto, nell'ordine; t: l'istante di arrivo."""
        self.annulla_se_scaduto(t)
        nel_pacchetto, eventi = None, False
        for c, b in comandi:
            if c == "Time" and len(b) >= 4:
                x = self.cad.da_etichetta(b[0], b[1], b[2], b[3])
                if x is not None:
                    nel_pacchetto = x
            eventi |= c in EVENTI
        for c, b in comandi:
            if c == "InPr" and len(b) >= 26:
                self.nomi[struct.unpack(">H", b[0:2])[0]] = b[2:22].split(b"\0")[0].decode("utf-8", "replace")
                self.rev += 1
                self.tagli_cambiati = True
            elif c == "AuxS" and len(b) >= 4:
                self.aux[b[0] + 1] = struct.unpack(">H", b[2:4])[0]
                self.cambiato = True
            elif c == "TrSS" and len(b) >= 2 and b[0] == 0:
                self.stile = b[1]
            elif c == "PrvI" and len(b) >= 4 and b[0] == 0:
                self.pvw = struct.unpack(">H", b[2:4])[0]
                self.cambiato = True
            elif c == "InCm":
                self.pronto = True
                if self.pgm0 is None:
                    self.pgm0 = self.programma
                    self.tagli_cambiati = True
                    self.rev += 1
                self.cambiato = True
            elif c == "PrgI" and len(b) >= 4 and b[0] == 0:
                s = struct.unpack(">H", b[2:4])[0]
                if self.pronto and s != self.programma and not self.mix:
                    self._taglio("cut", 0, s, t, nel_pacchetto)
                elif self.mix and self.tagli:       # il mix finisce qui: durata vera e sorgente vera
                    self.tagli[-1].update(d=durata_mix(t - self.mix_da, self.periodo, self.tagli[-1]["d"]), s=s)
                    self.rev += 1
                    self.tagli_cambiati = True
                self.mix, self.finito_da = False, None   # PrgI arriva a mix finito
                self.programma = self.pgm = s
                self.cambiato = True
            elif c == "TrPs" and len(b) >= 3 and b[0] == 0 and self.pronto:
                if b[1] and self.finito_da is not None:
                    self.annulla_se_scaduto(None)
                if b[1] and not self.mix:
                    self.mix, self.mix_da, self.prima_del_mix = True, t, self.programma
                    self._taglio("mix", durata_dichiarata(b[2], self.cad), self.pvw, t, nel_pacchetto)
                    self.programma = self.pvw
                    self.cambiato = True
                elif not b[1] and self.mix and self.finito_da is None:
                    self.finito_da = t
                    self.cambiato = True
        if nel_pacchetto is not None and not eventi:
            self.tempo = (nel_pacchetto, t)
        if self.muto:
            self.muto = False
            self.cambiato = True

    def scrivi(self, forza=False):
        ora = time.monotonic()
        if self.file_vivo and (forza or (self.cambiato and ora - self.scritto >= 0.05) or ora - self.scritto >= 1.0):
            if scrivi_subito(self.file_vivo, {
                    "t": round(time.time(), 3), "ip": self.ip, "pronto": self.pronto, "muto": self.muto, "errore": self.errore,
                    "pgm": self.pgm, "pvw": self.pvw, "mix": self.mix,
                    "aux": {str(k): v for k, v in sorted(self.aux.items())},
                    "cut": self.n_cut, "mix_n": self.n_mix, "rev": self.rev}):
                self.scritto, self.cambiato = ora, False
        if self.file_tagli and (forza or (self.tagli_cambiati and ora - self.scritti_tagli >= 0.2)):
            if scrivi_subito(self.file_tagli, {
                    "rev": self.rev, "fps": self.cad.fps, "pgm0": self.pgm0,
                    "nomi": {str(k): v for k, v in sorted(self.nomi.items())},
                    "tagli": self.tagli}):
                self.scritti_tagli, self.tagli_cambiati = ora, False


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--uscita", help="raw log, one command per line; without it nothing is logged")
    ap.add_argument("--vivo", help="live state for the recorder page")
    ap.add_argument("--tagli", help="cuts and dissolves since the connection, for the Program lane")
    ap.add_argument("--modo", default="1080p25", help="recorder format, for the timecode of the cuts")
    ap.add_argument("--ip", default="192.168.10.240")
    ap.add_argument("--secondi", type=float, default=0, help="0: until standard input is closed")
    a = ap.parse_args()
    ascolto = not a.uscita                 # da fermo: solo lo stato dal vivo, ed esce se l'ATEM tace

    stop = threading.Event()
    if a.secondi > 0:
        threading.Timer(a.secondi, stop.set).start()
    else:
        threading.Thread(target=lambda: (sys.stdin.read(), stop.set()), daemon=True).start()

    vivo = Vivo(a.vivo, a.tagli, Cadenza.da_modo(a.modo), a.ip) if (a.vivo or a.tagli) else None
    diario = Diario(a.uscita) if a.uscita else None
    conti = {"pacchetti": 0, "fuori_ordine": 0, "doppi": 0, "silenzi": 0, "riagganci": 0}
    if diario:
        if diario.ripresa:                 # rilanciato a metà registrazione: è un riaggancio come gli altri
            conti["riagganci"] = 1
            diario.riga(perf_ns=time.perf_counter_ns(), riaggancio=1, ripresa=True)
            if vivo:
                vivo.riprendi()
        else:
            diario.riga(inizio_epoch=time.time(), inizio_perf_ns=time.perf_counter_ns(), ip=a.ip)
        diario.scarica(forza=True)
    s, r = aggancia(a.ip), Ricevitore(conti)
    comandi, stato, ultimo, rete_giu, storti, codice = 0, False, time.monotonic(), False, 0, 0
    try:
        while not stop.is_set():
            if vivo:
                vivo.scrivi()
            if diario:
                diario.scarica()
                if vivo and diario.errore != vivo.errore:
                    vivo.errore, vivo.cambiato = diario.errore, True
            d = None
            if s is None:                                          # la rete non c'è: si riprova coi silenzi
                stop.wait(0.2)
            else:
                try:
                    d, _ = s.recvfrom(65535)
                except socket.timeout:
                    pass
                except OSError as e:                               # ATEM spento (10054) o rete caduta: è un silenzio
                    if not rete_giu and diario:
                        diario.riga(perf_ns=time.perf_counter_ns(), avviso=f"network error: {e!r}")
                    rete_giu = True
                    stop.wait(0.05)
            # il silenzio si misura dall'ultimo pacchetto preso: un ATEM che rimanda soltanto
            # pacchetti che non si possono prendere è come un ATEM che tace
            zitto = time.monotonic() - ultimo
            if zitto > RIAGGANCIO:                                 # l'ATEM tace: lo si dice nel registro
                if diario:
                    diario.riga(perf_ns=time.perf_counter_ns(), avviso="ATEM not answering for 3 s")
                if vivo and not vivo.muto:
                    vivo.muto, vivo.cambiato = True, True
                if ascolto and zitto > 5:
                    codice = 2                                     # il registratore lo rilancia, con un aggancio nuovo
                    break
                if diario:                                         # registrando non ci si ferma: si riaggancia
                    if s:
                        s.close()
                    s, r = aggancia(a.ip), Ricevitore(conti)
                    conti["silenzi"] += 1
                    conti["riagganci"] += 1
                    diario.riga(perf_ns=time.perf_counter_ns(), riaggancio=conti["riagganci"])
                    if vivo:
                        vivo.mix, vivo.finito_da = False, None     # un mix in corso è finito senza che si sia visto
                    print("ATEM log: no answer for 3 s, connecting again", flush=True)
                    ultimo = time.monotonic()
                    continue                                       # d, se c'è, era del socket di prima
            if d is None:
                continue
            t = time.perf_counter_ns()
            cosa, risposta, nel = r.prendi(d)
            if risposta:
                try:
                    s.sendto(risposta, (a.ip, sessione_atem.PORTA))
                except OSError:
                    pass                                           # non confermato: l'ATEM lo rimanda
            if cosa == RIFIUTATO:
                if ascolto:                                        # da fermo lo si dice e il registratore riprova
                    raise RuntimeError(f"connection refused, code {r.codice}")
                # registrando si riprova. Il codice 4 l'ATEM lo manda quando la risposta al saluto
                # si era persa e la sessione è scaduta: dopo non arriva niente (sezione 9.100)
                diario.riga(perf_ns=t, avviso=f"ATEM answered the connection with code {r.codice}")
                ultimo = time.monotonic() - RIAGGANCIO + 1.0       # si saluta di nuovo fra un secondo
                continue
            if cosa not in (SALUTATO, PRESO):
                continue
            ultimo, rete_giu = time.monotonic(), False
            comandi += len(nel)
            for nome, b in nel:
                if diario:
                    diario.riga(perf_ns=t, cmd=nome, hex=b.hex())
                if nome == "InCm" and not stato:
                    stato = True
                    if diario:
                        print("ATEM log: initial state received", flush=True)
            if vivo and nel:
                try:
                    vivo.pacchetto(nel, t)
                except Exception as e:                             # la pagina perde un evento, il registro no
                    storti += 1
                    if diario and storti <= 20:
                        diario.riga(perf_ns=t, errore=repr(e))
    except Exception as e:
        if diario:
            diario.riga(perf_ns=time.perf_counter_ns(), errore=repr(e))
            print("ATEM log: error", repr(e), flush=True)
        if vivo:
            vivo.errore = str(e)
        codice = 1
    finally:
        if s:
            s.close()
        if vivo:
            vivo.muto = vivo.muto or codice != 0
            vivo.scrivi(forza=True)
        if diario:
            diario.riga(perf_ns=time.perf_counter_ns(), fine=True, comandi=comandi, **conti)
            diario.scarica(forza=True)
            diario.f.close()
    if diario:
        print(f"ATEM log: {comandi} commands, {conti['fuori_ordine']} packets out of order resent by the ATEM, "
              f"{conti['riagganci']} reconnections", flush=True)
    return codice


if __name__ == "__main__":
    sys.exit(main())
