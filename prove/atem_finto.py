"""Un ATEM finto su questo computer, per le prove: saluto, stato iniziale, Time, tagli e dissolvenze.

Fa quello che del vero conta per il registratore: numera i pacchetti, considera la conferma del numero N come
«ricevuto tutto fino a N» e rimanda quello che viene dopo. Può perdere un pacchetto, tacere, spegnersi di
colpo e riaccendersi con un'altra sorgente in onda. Ascolta solo su questo computer: nessun apparecchio è coinvolto.
Con ip="127.0.0.2" due ATEM finti stanno insieme sulla stessa porta, che per il vero è sempre la 9910.
"""
import socket, struct, threading, time


def pacchetto(flag, sessione, ack=0, numero=0, dati=b""):
    return struct.pack(">HHHHHH", (flag << 11) | (12 + len(dati)), sessione, ack, 0, 0, numero) + dati


def comando(nome, dati):
    return struct.pack(">HH", 8 + len(dati), 0) + nome.encode() + dati


def ingresso(n, nome):
    return comando("InPr", struct.pack(">H", n) + nome.encode()[:20].ljust(20, b"\0") + f"CAM{n}".encode()[:4].ljust(4, b"\0") + bytes(10))


def prgi(n):
    return comando("PrgI", struct.pack(">BBH", 0, 0, n))


def prvi(n):
    return comando("PrvI", struct.pack(">BBHI", 0, 0, n, 0))


def trps(attiva, rimasti, posizione=0):
    return comando("TrPs", struct.pack(">BBBBHH", 0, attiva, rimasti, 0, posizione, 0))


class AtemFinto:
    def __init__(self, porta=9910, fps=25, nomi=None, video_mode=10, perdi=(), ip="127.0.0.1"):
        """perdi: i numeri dei pacchetti dello stato iniziale che la prima volta non arrivano."""
        self.ip, self.porta, self.fps, self.video_mode = ip, porta, fps, video_mode
        self.nomi = nomi or {n: f"Camera {n}" for n in range(1, 9)}
        self.aux = {n: n for n in range(1, 9)}
        self.pgm, self.pvw = 1, 2
        self.muto, self.agganci, self.ricevuti = False, 0, []
        self.perdi = set(perdi)
        self.s = None
        self.lucchetto = threading.RLock()
        self.accendi()

    def accendi(self):
        self.s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.s.bind((self.ip, self.porta))
        self.s.settimeout(0.02)
        self.acceso, self.clienti = True, {}
        self.filo = threading.Thread(target=self._gira, daemon=True)
        self.filo.start()
        return self

    def spegni(self):
        """Di colpo, come quando salta la corrente: a chi scrive ancora Windows risponde 10054."""
        self.acceso = False
        self.filo.join()
        self.s.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        if self.acceso:
            self.spegni()

    # ------------------------------------------------------------ quello che manda
    def tempo(self):
        t = time.time()
        o = time.localtime(t)
        return comando("Time", bytes([o.tm_hour, o.tm_min, o.tm_sec, int(t % 1 * min(self.fps, 30)), 0, 0, 0, 0]))

    def manda(self, *comandi):
        with self.lucchetto:
            for c in self.clienti.values():
                c["coda"].append(b"".join(comandi))
                self._spedisci(c, len(c["coda"]))

    def taglia(self, n):
        self.pvw, self.pgm = self.pgm, n
        self.manda(prgi(self.pgm), prvi(self.pvw), self.tempo())

    def dissolvi(self, n, fotogrammi=25):
        """Una dissolvenza vera, col suo tempo: TrPs all'inizio, PrgI e TrPs a zero alla fine."""
        self.pvw = n
        self.manda(prvi(n))
        self.manda(trps(1, fotogrammi - 1, 10000 // fotogrammi), self.tempo())
        time.sleep((fotogrammi - 1) / self.fps)
        self.pgm, self.pvw = n, self.pgm
        self.manda(prgi(self.pgm), prvi(self.pvw), trps(0, 0), self.tempo())

    def _iniziale(self):
        return ([comando("_pin", b"ATEM finto".ljust(44, b"\0")) + comando("VidM", bytes([self.video_mode, 0, 0, 0]))]
                + [ingresso(n, x) for n, x in self.nomi.items()]
                + [comando("AuxS", struct.pack(">BBH", n - 1, 0, x)) for n, x in self.aux.items()]
                + [comando("TrSS", bytes([0, 0, 1, 0, 0, 0, 0, 0])) + prgi(self.pgm) + prvi(self.pvw)]
                + [comando("InCm", b"\1\0\0\0")])

    def _spedisci(self, c, numero):
        if self.muto:
            return
        if numero in self.perdi:                 # la prima volta si perde, poi arriva
            self.perdi.discard(numero)
            return
        try:
            self.s.sendto(pacchetto(0x01, c["sessione"], 0, numero, c["coda"][numero - 1]), c["chi"])
        except OSError:
            pass

    def _gira(self):
        ultimo_tempo = 0
        while self.acceso:
            try:
                d, chi = self.s.recvfrom(4096)
            except OSError:
                d = None
            with self.lucchetto:
                if d and not self.muto:
                    self._arrivato(d, chi)
                ora = time.monotonic()
                for c in self.clienti.values():
                    # non confermati da un quinto di secondo: si rimandano, dal primo in poi
                    if c["confermato"] < len(c["coda"]) and ora - c["rimandato"] > 0.2:
                        c["rimandato"] = ora
                        for n in range(c["confermato"] + 1, len(c["coda"]) + 1):
                            self._spedisci(c, n)
                if ora - ultimo_tempo > 0.4 and self.clienti:
                    ultimo_tempo = ora
                    self.manda(self.tempo())

    def _arrivato(self, d, chi):
        flag, ack, numero = d[0] >> 3, *struct.unpack(">H", d[4:6]), *struct.unpack(">H", d[10:12])
        if flag & 0x02:
            self.agganci += 1
            sess = 0x8000 + self.agganci
            self.clienti = {chi: {"chi": chi, "sessione": sess, "coda": [], "confermato": 0, "rimandato": time.monotonic()}}
            self.s.sendto(pacchetto(0x02, sess, 0, 0, bytes([2, 0, 0, 0, 0, 0, 0, 0])), chi)
            for x in self._iniziale():
                self.manda(x)
            return
        c = self.clienti.get(chi)
        if not c:
            return
        if flag & 0x10:
            c["confermato"] = max(c["confermato"], ack)
        if flag & 0x01:
            self._comandato(d[12:])
            self.s.sendto(pacchetto(0x10, c["sessione"], numero), chi)

    def _comandato(self, d):
        n = struct.unpack(">H", d[0:2])[0]
        nome, b = d[4:8].decode(), d[8:n]
        self.ricevuti.append((nome, bytes(b)))
        if nome == "CAuS":
            self.aux[b[1] + 1] = struct.unpack(">H", b[2:4])[0]
            self.manda(comando("AuxS", struct.pack(">BBH", b[1], 0, self.aux[b[1] + 1])))
        elif nome == "CVdM":
            self.video_mode = b[0]
            self.manda(comando("VidM", bytes([b[0], 0, 0, 0])))
