"""Dal registro dell'ATEM (atem.jsonl di registro_atem.py) la lista dei tagli del M/E 1, in timecode.

La regola è quella misurata nella sezione 9.48:
  - taglio: arriva PrgI; l'ultimo fotogramma SDI arrivato in quel momento ha il timecode X,
    la nuova immagine compare su X+2
  - dissolvenza: stesso calcolo sul primo TrPs, la durata è data dai fotogrammi rimasti + 1;
    il PrgI che arriva alla fine del mix non è un taglio. Dalla beta 15 (sezione 9.107) la durata si
    controlla col tempo fra i due: a 50, 59,94 e 60p l'ATEM conta un fotogramma su due e le dissolvenze
    uscivano lunghe la metà; vale anche per la leva a mano e per un mix troncato con un CUT
  - transizione annullata: il TrPs torna a zero senza nessun PrgI, in onda c'è ancora la camera di prima
X si prende dagli arrivi dei fotogrammi scritti nel CSV di una traccia del registratore, che usa
lo stesso orologio di Windows del registro. ⚠ 31 ottobre: l'arrivo è quello SUL CAVO, hw_us, uguale per
tutte le schede perché è il ritmo del segnale dell'ATEM, e non quello al programma, hw_us + ritardo_us,
che dipende dal driver di ogni scheda: la Duo 2.2 consegna 2 ms dopo la Duo 2.1 e, col PrgI che arriva
2,0-2,3 ms dopo l'inizio del fotogramma sul cavo, bastava a spostare tutti i tagli di uno. Il confronto
si fa a metà fotogramma, così il messaggio ha una ventina di millisecondi di margine da tutte e due le
parti. Provato su dieci registrazioni con stacchi barre-nero: 96 controlli esatti su 96, qualunque
scheda faccia da riferimento. Senza CSV si prende dal Time che l'ATEM mette nello
stesso pacchetto del taglio, meno uno.
⚠ Sezione 9.52: quel Time porta già il fotogramma successivo, X+1, mentre i Time regolari, ogni
10 fotogrammi, portano quello che sta arrivando. Contare dall'ultimo Time ricevuto dava quindi un
fotogramma di troppo su tutti i tagli.

Dallo stato iniziale prende anche i nomi degli ingressi (InPr) e lo stile di transizione (TrSS).

    py -3.13 tagli_da_atem.py <atem.jsonl> [--da 22:10:00:00 --a 22:11:00:00]
"""
import argparse, bisect, csv, json, re, struct, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from cadenza import Cadenza, righe_csv_traccia, vicino
from registro_atem import ATTESA_PRGI, durata_dichiarata, durata_mix

FPS = 25                     # le funzioni accettano anche una Cadenza (sezione 9.79)
STILI = {0: "mix", 1: "dip", 2: "wipe", 3: "DVE", 4: "sting"}


def tc_da_testo(s, fps=FPS):
    return Cadenza.di(fps).da_testo(s)


def tc_testo(n, fps=FPS):
    return Cadenza.di(fps).testo(n)


def arrivi_da_csv(percorso, fps=FPS, orologio_computer=False):
    """Dal CSV di una traccia: (istante in µs, timecode) dei fotogrammi col RP188. L'istante è l'inizio
    del fotogramma sul cavo meno mezzo fotogramma: il PrgI arriva ~2 ms dopo l'inizio di X e cade così
    a metà fra due confronti invece che sul bordo.

    Si tengono tutti i fotogrammi col segnale a partire dal primo RP188 letto, non solo quelli col RP188:
    a 50, 59.94 e 60p l'ATEM lo manda su un fotogramma su due (sonda del 17 novembre 2026, sezione 9.80)
    e col solo RP188 un taglio arrivato dopo il fotogramma «stimato» veniva datato uno prima. Il
    timecode degli altri è quello scritto nel file e l'istante viene dalla scheda. Senza nessun RP188
    la traccia non dà arrivi: il suo timecode sarebbe quello del computer e non quello dell'ATEM.

    orologio_computer: per le registrazioni in cui nessuna traccia ha il RP188, per esempio da convertitori HDMI
    che non lo passano. I file portano allora l'ora del computer: valgono tutti i fotogrammi, e leggi() porta
    l'ora dell'ATEM su quella dei file (sezione 9.108)."""
    # Negli interlacciati l'ATEM lavora a campi e il PrgI arriva ~2 ms dopo l'inizio di uno dei due campi,
    # anche del secondo, a 0,55 fotogrammi: lo stacco cade lo stesso all'inizio del fotogramma dopo X+1.
    # Il margine è allora mezzo campo, un quarto di fotogramma (prova del 17 novembre 2026, sezione 9.80)
    c = Cadenza.di(fps)
    mezzo = 1e6 / c.fps / (4 if c.interlacciato else 2)
    out = []
    agganciato = orologio_computer
    for r in righe_csv_traccia(percorso):
        try:
            agganciato = agganciato or (r["tc"] and r["tc_dal_segnale"] == "1")
            if agganciato and r["tc"] and (orologio_computer or r["segnale"] == "1"):
                out.append((int(r["hw_us"]) - mezzo, tc_da_testo(r["tc"], fps)))
        except KeyError:
            return []                                    # non è il CSV di una traccia
        except ValueError:
            continue                                     # una riga rovinata non ferma le altre
    return sorted(set(out))


def righe_registro(percorso):
    """Le righe di atem.jsonl. Dopo un'interruzione di corrente l'ultima può essere scritta a metà e dopo un
    guasto del disco può esserci di tutto: quelle che non si leggono si saltano, il resto vale."""
    rotte = 0
    with open(percorso, encoding="utf-8", errors="replace") as f:
        for testo in f:
            if not testo.strip():
                continue
            try:
                r = json.loads(testo)
                if not isinstance(r, dict):
                    raise ValueError("not a log line")
                if "cmd" in r:
                    bytes.fromhex(r["hex"]), int(r["perf_ns"])
            except (ValueError, KeyError, TypeError):
                rotte += 1
                continue
            yield r
    if rotte:
        print(f"⚠ ATEM log: {rotte} unreadable line{'s' if rotte > 1 else ''} skipped", file=sys.stderr)


def nomi_ingressi(percorso):
    """{numero ingresso ATEM: (nome lungo, nome corto)}, dagli InPr dello stato iniziale."""
    nomi = {}
    for r in righe_registro(percorso):
        if r.get("cmd") == "InPr":
            b = bytes.fromhex(r["hex"])
            if len(b) >= 26:
                nomi[struct.unpack(">H", b[0:2])[0]] = (b[2:22].split(b"\0")[0].decode("utf-8", "replace"),
                                                         b[22:26].split(b"\0")[0].decode("utf-8", "replace"))
    return nomi


class SenzaTimecode(Exception):
    pass


def solo_insoliti(tagli, cad):
    """Toglie la nota «network and frames disagree» quando la differenza è quella di sempre.

    Sopra i 45 fps un fotogramma dura meno di 20 ms e il Time della rete dice uno o due fotogrammi prima di quello
    appena arrivato sul cavo: gli stacchi sono giusti, perché la timeline usa i fotogrammi, ma ognuno riceveva un marker
    giallo (segnalato da un tester, sezione 9.104). Resta la nota sugli stacchi che si scostano da quella differenza."""
    if cad.fps <= 45 or not tagli:
        return
    segno = re.compile(r"⚠ network and frames disagree: ([+-]\d+)")
    trovati = [segno.search(t["nota"]) for t in tagli]
    scarti = [int(m.group(1)) if m else 0 for m in trovati]
    solito = max(sorted(set(scarti), key=abs), key=scarti.count)
    for t, m, s in zip(tagli, trovati, scarti):
        if m and abs(solito) <= 2 and abs(s - solito) <= 1:
            t["nota"] = " ".join(t["nota"].replace(m.group(0), "").split())


def leggi(percorso, fps=FPS, arrivi=None, inizio=None):
    """Restituisce (tagli, nomi, programma_a).

    tagli: lista di dict {tc, tipo «cut» o «mix», durata, sorgente, nota} in ordine di tempo. Il tc continua
    a crescere dopo la mezzanotte invece di ripartire da zero (tc_testo lo riporta nelle 24 ore), così
    l'ordine e le differenze restano giusti. Con inizio, il timecode del primo fotogramma registrato, c'è
    anche «fr»: i fotogrammi da lì.
    nomi: {numero ingresso ATEM: (nome lungo, nome corto)}.
    programma_a(tc): la sorgente in onda sul M/E 1 a quel timecode.
    arrivi: quelli di arrivi_da_csv; senza, si usa solo la rete.
    """
    righe = list(righe_registro(percorso))
    comandi = [r for r in righe if "cmd" in r]
    cad = Cadenza.di(fps)
    periodo = 1e9 / cad.fps

    # il Time di ogni pacchetto, e quelli regolari per i pacchetti che non ne hanno
    nel_pacchetto, regolari = {}, []
    for r in comandi:
        if r["cmd"] == "Time":
            b = bytes.fromhex(r["hex"])
            if len(b) < 4:
                continue
            # Il Time dell'ATEM: ore, minuti, secondi, fotogrammi; col drop-frame l'etichetta (sezione 9.79)
            x = cad.da_etichetta(b[0], b[1], b[2], b[3])
            if x is not None:
                nel_pacchetto[r["perf_ns"]] = x
    eventi = {r["perf_ns"] for r in comandi if r["cmd"] in ("PrgI", "PrvI", "TrPs", "TlIn", "TlSr")}
    regolari = sorted((t, v) for t, v in nel_pacchetto.items() if t not in eventi)
    if not regolari:
        raise SenzaTimecode("the ATEM sent no timecode, so its cuts cannot be placed")
    istanti = [t for t, _ in regolari]
    istanti_arrivo = [a for a, _ in arrivi or []]
    # Se i file non portano il timecode dell'ATEM ma l'ora del computer, i due orologi segnano ore diverse e i tagli
    # cadevano fuori dalla registrazione, senza un avviso: il 22 dicembre 2026, con l'ATEM vero e nessun cavo SDI,
    # dieci su dieci. L'ora dell'ATEM si porta su quella dei file, e il taglio lo data comunque il fotogramma arrivato
    # in quel momento (sezione 9.108). Uno o due fotogrammi sono la differenza di sempre fra rete e cavo.
    distanze = []
    for t, v in regolari if arrivi else []:
        i = bisect.bisect_right(istanti_arrivo, t / 1000) - 1
        if i >= 0 and t / 1000 - istanti_arrivo[i] <= 2 * periodo / 1000:
            distanze.append(vicino(arrivi[i][1] - v, 0, cad.giorno))
    sfasamento = sorted(distanze)[len(distanze) // 2] if distanze else 0
    if abs(sfasamento) > 2:
        print(f"the files do not carry the ATEM timecode ({sfasamento:+d} frames apart): the cuts are placed by their time of arrival")
        nel_pacchetto = {t: (v + sfasamento) % cad.giorno for t, v in nel_pacchetto.items()}
        regolari = [(t, (v + sfasamento) % cad.giorno) for t, v in regolari]
    else:
        sfasamento = 0
    t_base, tc_base = regolari[0]                        # da qui i timecode si contano in continuo

    def in_arrivo(t):
        """Il timecode X dell'ultimo fotogramma arrivato all'istante t, e da quale fonte."""
        rete = nel_pacchetto[t] - 1 if t in nel_pacchetto else None
        if rete is None:
            i = max(bisect.bisect_right(istanti, t) - 1, 0)
            rete = regolari[i][1] + int((t - regolari[i][0]) // periodo)
        i = bisect.bisect_right(istanti_arrivo, t / 1000) - 1
        if i < 0 or t / 1000 - istanti_arrivo[i] > 2 * periodo / 1000:
            return rete, ""                              # nessun fotogramma vicino: vale la rete
        x = arrivi[i][1]
        scarto = vicino(rete - x, 0, cad.giorno)
        if sfasamento and abs(scarto) <= 2:              # due orologi diversi non vanno mai al fotogramma
            scarto = 0
        return x, "" if scarto == 0 else f"⚠ network and frames disagree: {scarto:+d}"

    def continuo(x, t):
        """Il timecode x arrivato all'istante t, contato oltre la mezzanotte: il giro di 24 ore più vicino al
        tempo passato dall'inizio del registro."""
        return vicino(x, tc_base + (t - t_base) / periodo, cad.giorno)

    nomi, tagli = nomi_ingressi(percorso), []
    programma = anteprima = None
    iniziale = None                                      # in onda prima del primo taglio
    # quando arrivano i PrgI del M/E 1: una transizione si chiude con uno di questi, nello stesso pacchetto
    # del TrPs a zero o subito dopo. Senza, è stata annullata
    cambi = [r["perf_ns"] for r in comandi if r["cmd"] == "PrgI" and r["hex"][:2] == "00"]
    arriva_prgi = lambda t: any(0 <= x - t <= ATTESA_PRGI * periodo for x in cambi[bisect.bisect_left(cambi, t):][:1])
    stile, in_mix, pronto = 0, False, False
    prima_del_mix, mix_da = None, 0
    # Dalla beta 13 il registro si riaggancia se l'ATEM tace (sezione 9.100): l'ATEM rimanda lo stato
    # iniziale, e un PrgI diverso lì dentro è un taglio fatto mentre non rispondeva, all'ora del ritorno.
    riagganciato = False
    # Le registrazioni fino alla beta 12 potevano perdere InCm (sezione 9.100): senza, lo stato si
    # considera completo un secondo dopo il primo comando, quando lo stato iniziale è finito da un pezzo
    senza_incm = not any(r["cmd"] == "InCm" for r in comandi)
    pronto_da = comandi[0]["perf_ns"] + 1_000_000_000 if comandi and senza_incm else None
    for r in righe:
        if "riaggancio" in r:
            riagganciato, in_mix = True, False
            continue
        if "cmd" not in r:
            continue
        if pronto_da is not None and not pronto and r["perf_ns"] >= pronto_da:
            pronto, iniziale = True, programma
        b = bytes.fromhex(r["hex"])
        c = r["cmd"]
        if len(b) < {"PrgI": 4, "PrvI": 4, "TrPs": 3, "TrSS": 2}.get(c, 0):
            continue
        if c == "TrSS" and b[0] == 0:
            stile = b[1]
        elif c == "PrvI" and b[0] == 0:
            anteprima = struct.unpack(">H", b[2:4])[0]
        elif c == "InCm":
            if not pronto:
                iniziale = programma
            pronto, riagganciato = True, False
        elif c == "PrgI" and b[0] == 0:
            s = struct.unpack(">H", b[2:4])[0]
            if pronto and s != programma and not in_mix:
                x, nota = in_arrivo(r["perf_ns"])
                if riagganciato:
                    nota = ("⚠ switched while the ATEM was not answering: the cut is placed when it answered again " + nota).strip()
                tagli.append({"tc": continuo(x + 2, r["perf_ns"]), "tipo": "cut", "durata": 0, "sorgente": s,
                              "nota": nota, "perf_ns": r["perf_ns"]})
            elif pronto and in_mix:
                m = tagli[-1]
                m["durata"] = durata_mix(r["perf_ns"] - mix_da, periodo, m["durata"])
                if s != programma:                       # in onda c'è quello che dice il PrgI
                    m["nota"] = f"{m['nota']} ⚠ preview changed during the mix: it ends on {s}, not on {programma}".strip()
                    m["sorgente"] = s
            in_mix = False                               # PrgI arriva a mix finito
            programma = s
        elif c == "TrPs" and b[0] == 0 and pronto:
            if b[1] and not in_mix:
                in_mix, prima_del_mix, mix_da = True, programma, r["perf_ns"]
                x, nota = in_arrivo(r["perf_ns"])
                if stile != 0:
                    nota = f"{STILI.get(stile, stile)} transition, edited as mix " + nota
                tagli.append({"tc": continuo(x + 2, r["perf_ns"]), "tipo": "mix", "durata": durata_dichiarata(b[2], cad),
                              "sorgente": anteprima, "perf_ns": r["perf_ns"], "nota": nota.strip()})
                programma = anteprima                    # da qui la sorgente in onda è quella nuova
            elif not b[1] and in_mix and not arriva_prgi(r["perf_ns"]):   # finita senza PrgI: la leva è tornata indietro
                in_mix = False
                tagli.pop()
                programma = prima_del_mix

    if inizio is not None:
        inizio = vicino(inizio, tc_base, cad.giorno)
        for t in tagli:
            t["fr"] = t["tc"] - inizio

    def programma_a(tc):
        s, tc = iniziale, vicino(tc, tc_base, cad.giorno)
        for t in tagli:
            if t["tc"] <= tc:
                s = t["sorgente"]
        return s

    solo_insoliti(tagli, cad)
    return tagli, nomi, programma_a


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("registro")
    ap.add_argument("--da")
    ap.add_argument("--a")
    ap.add_argument("--csv", help="CSV of a recorder track, for the frame arrival times")
    a = ap.parse_args()
    tagli, nomi, programma_a = leggi(a.registro, arrivi=arrivi_da_csv(a.csv) if a.csv else None)
    da = tc_da_testo(a.da) if a.da else None
    fino = tc_da_testo(a.a) if a.a else None
    nome = lambda s: nomi.get(s, (str(s), ""))[0]
    if da is not None:
        print("on air at start:", nome(programma_a(da)))
    for t in tagli:
        if (da is None or t["tc"] >= da) and (fino is None or t["tc"] < fino):
            print(tc_testo(t["tc"]), t["tipo"], t["durata"] or "", "→", nome(t["sorgente"]), t["nota"])


if __name__ == "__main__":
    main()
