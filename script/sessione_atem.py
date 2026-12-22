"""Il colloquio in rete con l'ATEM, UDP 9910, scritto una volta sola (beta 15, sezione 9.107).

Fino alla beta 14 era ricopiato in quattro script, e la correzione della beta 13 sui pacchetti fuori ordine
(sezione 9.100) era arrivata solo a registro_atem.py: gli altri tre, con un solo pacchetto perso, restavano
senza un nome o senza il formato. Qui sta tutto quello che vale per tutti:

- i pacchetti si prendono solo in ordine e si confermano solo quelli presi: l'ATEM legge una conferma come
  «ricevuto tutto fino a qui», quindi confermare dopo un buco gli fa credere arrivati anche quelli persi
- un errore di rete vale come un silenzio. Su Windows, se dall'altra parte non ascolta nessuno, recvfrom
  non tace ma dà ConnectionResetError 10054: succede a ogni ATEM che si spegne o si riavvia

Ricevitore non tocca la rete: prende i byte arrivati e dice cosa sono, così si prova senza ATEM.
Sessione è una connessione aperta, con un filo che ascolta e i comandi mandati uno alla volta.
"""
import socket, struct, threading, time

PORTA = 9910
ID_MAX = 0x8000                 # i numeri dei pacchetti dell'ATEM girano a 15 bit
BUFFER = 4 << 20                # ricezione: lo stato iniziale di un Constellation 4K supera gli 11.000 comandi
ATTESA_SALUTO = 1.5             # secondi senza risposta al saluto dopo cui si riprova, da una porta nuova

# cosa è un pacchetto arrivato
SALUTATO, RIFIUTATO, PRESO, DOPPIO, BUCO, SCARTATO = "salutato", "rifiutato", "preso", "doppio", "buco", "scartato"


def pacchetto(flag, sessione, ack=0, id_locale=0, dati=b""):
    return struct.pack(">HHHHHH", (flag << 11) | (12 + len(dati)), sessione, ack, 0, 0, id_locale) + dati


def comando(nome, dati):
    return struct.pack(">HH", 8 + len(dati), 0) + nome.encode("ascii") + dati


def piu_vecchio(a, b):
    """True se il pacchetto a viene prima di b, contando il giro dei 15 bit."""
    return a != b and (b - a) % ID_MAX < ID_MAX // 2


def comandi(d):
    """I comandi dentro un pacchetto: lista di (nome, dati), nell'ordine."""
    fine = min(struct.unpack(">H", d[0:2])[0] & 0x07FF, len(d))
    out, i = [], 12
    while i + 8 <= fine:
        n = struct.unpack(">H", d[i:i + 2])[0]
        if n < 8 or i + n > fine:
            break
        out.append((d[i + 4:i + 8].decode("ascii", "replace"), d[i + 8:i + n]))
        i += n
    return out


def aggancia(ip, attesa=0.5, porta=None):
    """Un socket nuovo, quindi una porta nuova, e il saluto: l'ATEM risponde con una sessione nuova.
    None se la rete non lascia nemmeno partire il saluto (cavo staccato, scheda di rete spenta)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(attesa)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, BUFFER)
    except OSError:
        pass
    try:
        s.sendto(pacchetto(0x02, 0x53AB, dati=bytes([1, 0, 0, 0, 0, 0, 0, 0])), (ip, porta or PORTA))
    except OSError:
        s.close()
        return None
    return s


class Ricevitore:
    """La regola dei pacchetti, senza la rete. Se ne fa uno nuovo a ogni aggancio."""

    def __init__(self, conti=None):
        self.sessione = None
        self.preso = None            # l'ultimo pacchetto preso in ordine; None finché l'ATEM non risponde al saluto
        self.codice = None           # il codice della risposta al saluto, quando non è 2
        self.confermati = set()      # i nostri comandi che l'ATEM ha confermato
        self.conti = conti if conti is not None else {"pacchetti": 0, "fuori_ordine": 0, "doppi": 0}

    def prendi(self, d):
        """(che cos'è, la conferma da mandare o None, i comandi)."""
        if len(d) < 12:
            return SCARTATO, None, []
        flag = d[0] >> 3
        sess, ack = struct.unpack(">HH", d[2:6])
        numero = struct.unpack(">H", d[10:12])[0]
        if flag & 0x02:                                        # risposta al saluto
            self.codice = d[12] if len(d) > 12 else None
            if self.codice != 2:
                return RIFIUTATO, None, []
            self.sessione, self.preso = sess, numero
            return SALUTATO, pacchetto(0x10, sess, 0), []
        if self.preso is None:                                 # un resto della sessione di prima
            return SCARTATO, None, []
        self.sessione = sess
        self.conti["pacchetti"] += 1
        if flag & 0x10:
            self.confermati.add(ack)
        if not flag & 0x01:
            return PRESO, None, comandi(d)
        if numero == (self.preso + 1) % ID_MAX:                # il prossimo: si prende e si conferma
            self.preso = numero
            return PRESO, pacchetto(0x10, sess, numero), comandi(d)
        if numero == self.preso or piu_vecchio(numero, self.preso):
            self.conti["doppi"] += 1                           # già preso: si conferma di nuovo l'ultimo
            return DOPPIO, pacchetto(0x10, sess, self.preso), []
        self.conti["fuori_ordine"] += 1                        # dopo un buco: senza conferma l'ATEM rimanda il mancante
        return BUCO, None, []


class NonRisponde(RuntimeError):
    pass


class Fermato(Exception):
    """Il registratore ha chiesto di smettere (tasto Stop o finestra chiusa)."""


class Sessione:
    """Una connessione che resta aperta: conferma quello che arriva, passa ogni comando a _comando(nome, dati)
    e ne manda aspettando la conferma. Chi la usa ridefinisce _comando; l'aggancio finisce con InCm, cioè
    a stato iniziale completo."""

    def __init__(self, ip, attesa=5.0, fermato=None):
        """attesa: quanti secondi per lo stato iniziale. fermato: una funzione che dice se smettere prima."""
        self.ip, self.id, self.basta = ip, 0, False
        self.pronto = threading.Event()
        self.rifiuto = None
        self.r, self.s = Ricevitore(), aggancia(ip, 0.2)
        threading.Thread(target=self._ascolta, daemon=True).start()
        t = time.monotonic()
        while not self.pronto.wait(0.1):
            if fermato and fermato():
                self.chiudi()
                raise Fermato("stopped before the ATEM answered: nothing was changed")
            if time.monotonic() - t > attesa:
                self.chiudi()
                motivo = f" (it refused the connection, code {self.rifiuto})" if self.rifiuto is not None else ""
                raise NonRisponde(f"the ATEM at {ip} did not answer within {attesa:g} s{motivo}: "
                                  "check that it is on and on the network")

    def _comando(self, nome, b):
        """Da ridefinire: un comando arrivato dall'ATEM."""

    def _ascolta(self):
        salutato = time.monotonic()
        while not self.basta:
            # senza risposta al saluto si riprova da una porta nuova: anche il saluto può perdersi
            if self.r.preso is None and time.monotonic() - salutato > ATTESA_SALUTO:
                if self.s:
                    self.s.close()
                self.r, self.s, salutato = Ricevitore(), aggancia(self.ip, 0.2), time.monotonic()
            if self.s is None:
                time.sleep(0.2)
                continue
            try:
                d, _ = self.s.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                time.sleep(0.02)                               # 10054 o rete caduta: è un silenzio
                continue
            cosa, risposta, lista = self.r.prendi(d)
            if cosa == RIFIUTATO:
                self.rifiuto = self.r.codice
            if risposta:
                self._manda(risposta)
            for nome, b in lista:
                try:
                    self._comando(nome, b)
                except (IndexError, struct.error):             # un comando più corto del previsto non ferma l'ascolto
                    pass
                if nome == "InCm":
                    self.pronto.set()

    def _manda(self, dati):
        try:
            if self.s:
                self.s.sendto(dati, (self.ip, PORTA))
                return True
        except OSError:
            pass
        return False

    def manda(self, nome, dati, fatto, attesa=1.0, prove=5):
        """Manda un comando e aspetta che l'ATEM lo confermi e che «fatto()» sia vero: lo stato nuovo è tornato."""
        self.id += 1
        pk = pacchetto(0x01, self.r.sessione or 0, 0, self.id, comando(nome, dati))
        for _ in range(prove):
            self._manda(pk)
            t = time.monotonic()
            while time.monotonic() - t < attesa:
                if self.id in self.r.confermati and fatto():
                    return True
                time.sleep(0.002)
        return False

    def chiudi(self):
        self.basta = True
        if self.s:
            self.s.close()
