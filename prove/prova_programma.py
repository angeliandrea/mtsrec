"""Le prove del programma compilato: partenza, richieste sbagliate, REC, ATEM che cade, STOP e riparazione.

Le lancia tutte.py con la cartella del programma; da solo: MTSREC_EXE=...\\mtsrec.exe python -m unittest prova_programma.
Ogni prova usa un profilo suo in una cartella provvisoria, un ATEM finto su questo computer e nessun HyperDeck: gli
apparecchi veri e le impostazioni di chi usa il computer non si toccano. Le prove che registrano vogliono una scheda
DeckLink, anche senza segnale, e su un computer che non ne ha si saltano. Gli ingressi si scelgono con MTSREC_PORTE,
i nomi separati da «|», per lasciare liberi quelli che un altro programma sta usando.
Beta 15, sezione 9.107.
"""
import ctypes, json, os, re, shutil, socket, subprocess, sys, tempfile, time, unittest
import urllib.error, urllib.parse, urllib.request
from pathlib import Path

from atem_finto import AtemFinto

EXE = os.environ.get("MTSREC_EXE", "")
FFMPEG, FFPROBE = shutil.which("ffmpeg"), shutil.which("ffprobe")
q = urllib.parse.quote


def porte_libere():
    if os.environ.get("MTSREC_PORTE"):
        return os.environ["MTSREC_PORTE"].split("|")
    if not EXE:
        return []
    t = subprocess.run([EXE, "--elenco"], capture_output=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=40).stdout
    return [m[1].strip() for m in re.finditer(r"^\s*\d+\s+(.+?)\s+input SDI", t, re.M)][1:]


PORTE = porte_libere()


class Programma:
    """Un registratore acceso con un profilo suo."""

    def __init__(self, porta, ingressi, ambiente=None, avvio=True, **impostazioni):
        self.base = Path(tempfile.mkdtemp(prefix="mtsrec prova "))
        self.dest = self.base / "Però Łódź"
        self.dest.mkdir()
        (self.base / "mtsrec").mkdir()
        self.porta, self.p = porta, None
        self.ambiente = dict(os.environ, USERPROFILE=str(self.base), **(ambiente(self) if ambiente else {}))
        d = dict(cartella=str(self.dest), nome="", modo="1080p25", mbit=36, audio=2, resolve=False, solo_tracce=True,
                 atem="127.0.0.2", hyperdeck="127.0.0.1", porta=porta, ritardi="", setup="", abbinamenti_hd="",
                 tracce="|".join(f"{i}=" for i in ingressi) or "none=")
        d.update(impostazioni)
        (self.base / "mtsrec" / "impostazioni.json").write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        if avvio:
            self.accendi()

    def accendi(self):
        self.uscita = open(self.base / "uscita.txt", "ab")
        self.p = subprocess.Popen([EXE, "--senza-browser"], env=self.ambiente, stdin=subprocess.PIPE, stdout=self.uscita,
                                  stderr=subprocess.STDOUT, cwd=self.base, creationflags=subprocess.CREATE_NO_WINDOW)
        self.aspetta(lambda: self.stato(), 40)

    def grezzo(self, percorso, tempo=20):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.porta}{percorso}", timeout=tempo) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def chiedi(self, percorso, tempo=20):
        return json.loads(self.grezzo(percorso, tempo)[1].decode("utf-8"))       # severo: un byte sbagliato è un errore

    def stato(self):
        return self.chiedi("/stato")

    def aspetta(self, cosa, secondi=20, ogni=0.1):
        fine = time.monotonic() + secondi
        while True:
            if self.p.poll() is not None:
                raise AssertionError(f"il programma è uscito con {self.p.returncode & 0xffffffff:#x}:\n{self.scritto()[-1500:]}")
            try:
                if r := cosa():
                    return r
            except (OSError, ValueError):
                pass
            if time.monotonic() > fine:
                raise AssertionError("non è successo in tempo:\n" + self.scritto()[-1500:])
            time.sleep(ogni)

    def fase(self, voluta, secondi=25):
        return self.aspetta(lambda: (s := self.stato())["fase"] == voluta and s, secondi)

    def scritto(self):
        return (self.base / "uscita.txt").read_bytes().decode("utf-8", "replace")

    def rec(self, **nomi):
        """nomi: porta=nome. Restituisce la risposta di /rec."""
        ingressi = {i["porta"]: i["n"] for i in self.stato()["ingressi"]}
        forza = nomi.pop("forza", True)
        nomi = nomi.pop("tracce")
        r = "armate=" + ",".join(str(ingressi[p]) for p in nomi) + "".join(f"&nome{ingressi[p]}={q(n)}" for p, n in nomi.items())
        return self.chiedi("/rec?" + r + ("&forza=1" if forza else ""))

    def spegni(self, secondi=15):
        """Come il tasto di chiusura. Restituisce quanto ci ha messo."""
        t = time.monotonic()
        if self.p and self.p.poll() is None:
            self.chiedi("/esci")
            self.p.wait(secondi)
        return time.monotonic() - t

    def butta(self):
        if self.p and self.p.poll() is None:
            self.p.kill()
            self.p.wait()
        self.uscita.close()
        shutil.rmtree(self.base, ignore_errors=True)


def pacchetti(f):
    r = subprocess.run([FFPROBE, "-v", "error", "-count_packets", "-select_streams", "v", "-show_entries",
                        "stream=nb_read_packets,r_frame_rate,field_order:stream_tags=timecode:format_tags=timecode", "-of", "json", f],
                       capture_output=True, encoding="utf-8", stdin=subprocess.DEVNULL)
    j = json.loads(r.stdout or "{}")
    v = (j.get("streams") or [{}])[0]
    return int(v.get("nb_read_packets", 0)), v.get("r_frame_rate", ""), v.get("field_order", "")


def intero(f):
    """Si decodifica tutto senza un errore."""
    r = subprocess.run([FFMPEG, "-v", "error", "-i", f, "-f", "null", "-"], capture_output=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
    return r.stderr.strip()


def tieni_aperto(f):
    """Come un altro programma che lo legge: non si può rinominare. Restituisce quello da chiudere."""
    k = ctypes.windll.kernel32
    k.CreateFileW.restype = ctypes.c_void_p
    return k.CreateFileW(str(f), 0x80000000, 1, None, 3, 0, None)


def chiudi_file(h):
    ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(h))


def interrotta(cartella, fps="25", secondi=2, taglia=0, vecchia=True, nome="Però sì.mov"):
    """Una registrazione rimasta a metà, col MOV a frammenti. taglia: quanti byte mancano in fondo."""
    cartella.mkdir(parents=True)
    f = cartella / nome
    alt = fps == "25i"
    video = ["-vf", "setfield=tff", "-flags", "+ildct+ilme", "-b:v", "120M"] if alt else ["-profile:v", "dnxhr_lb"]
    r = subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s=1920x1080:r={fps.rstrip('i')}:d={secondi}",
                        "-f", "lavfi", "-i", f"sine=r=48000:d={secondi}", "-c:v", "dnxhd", *video, "-pix_fmt", "yuv422p",
                        "-c:a", "pcm_s24le", "-ac", "2", "-timecode", "10:11:12:13", "-movflags", "frag_keyframe+empty_moov", "-frag_duration", "500000", f],
                       capture_output=True, encoding="utf-8", stdin=subprocess.DEVNULL)
    if r.returncode:
        raise AssertionError(r.stderr)
    if taglia:
        with open(f, "r+b") as g:
            g.truncate(f.stat().st_size - taglia)
    (cartella / "RECORDING IN PROGRESS.txt").write_text("x")
    if vecchia:
        t = time.time() - 600
        os.utime(f, (t, t))
    return f


@unittest.skipUnless(EXE and FFMPEG and FFPROBE, "vogliono mtsrec.exe e ffmpeg")
class Ripara(unittest.TestCase):
    """mtsrec --ripara: quello che resta dopo un'interruzione."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="mtsrec ripara "))
        self.addCleanup(shutil.rmtree, self.d, True)

    def ripara(self, cartella):
        r = subprocess.run([EXE, "--ripara", str(cartella)], capture_output=True, encoding="utf-8", errors="replace", timeout=60,
                           stdin=subprocess.DEVNULL, env=dict(os.environ, USERPROFILE=str(self.d)))
        return r.returncode & 0xffffffff, r.stdout + r.stderr

    def test_cadenze(self):
        """Niente fotogrammi dimezzati a 50, e l'interlacciato resta interlacciato (difetto 3)."""
        for fps, vera in (("25", "25/1"), ("50", "50/1"), ("30000/1001", "30000/1001"), ("25i", "25/1")):
            with self.subTest(fps=fps):
                c = self.d / ("Łódź " + fps.replace("/", "-"))
                f = interrotta(c, fps)
                prima = pacchetti(f)
                codice, testo = self.ripara(c)
                dopo = pacchetti(f)
                self.assertEqual(codice, 0, testo)
                self.assertGreaterEqual(dopo[0], prima[0] - 1, testo)
                self.assertEqual(dopo[1:], prima[1:])
                self.assertEqual(dopo[1], vera)
                self.assertEqual(intero(f), "")
                self.assertTrue((c / "interrotti" / f.name).exists())
                self.assertFalse((c / "RECORDING IN PROGRESS.txt").exists())

    def test_ultimo_fotogramma_a_meta(self):
        c = self.d / "a metà"
        f = interrotta(c, taglia=150_000)
        codice, testo = self.ripara(c)
        self.assertEqual(codice, 0, testo)
        self.assertGreater(pacchetti(f)[0], 20)
        self.assertEqual(intero(f), "")

    def test_file_occupato(self):
        """Aperto in un altro programma: resta tutto com'era, e quando si libera si ripara (difetto 5)."""
        c = self.d / "occupato"
        f = interrotta(c)
        prima = f.read_bytes()
        h = tieni_aperto(f)
        try:
            codice, testo = self.ripara(c)
        finally:
            chiudi_file(h)
        self.assertNotEqual(codice, 0, testo)
        self.assertLess(codice, 0x80000000, "è uscito con un errore di Windows: " + testo)
        self.assertEqual(f.read_bytes(), prima)
        self.assertTrue((c / "RECORDING IN PROGRESS.txt").exists())
        self.assertEqual(self.ripara(c)[0], 0)
        self.assertEqual(intero(f), "")

    def test_riparazione_fermata_a_meta(self):
        """Il registratore chiuso mentre riparava, con la beta 14: l'originale già in «interrotti» e al suo posto un
        file illeggibile, o niente. E una copia «.part» lasciata lì dalla beta 15."""
        for che in ("illeggibile", "niente", "part"):
            with self.subTest(che=che):
                c = self.d / che
                f = interrotta(c)
                if che == "part":
                    (c / (f.name + ".part")).write_bytes(b"resto" * 1000)
                else:
                    (c / "interrotti").mkdir()
                    f.rename(c / "interrotti" / f.name)
                    if che == "illeggibile":
                        f.write_bytes(b"\0" * 5000)
                codice, testo = self.ripara(c)
                self.assertEqual(codice, 0, testo)
                self.assertGreater(pacchetti(f)[0], 40, testo)
                self.assertEqual(intero(f), "")
                self.assertEqual([x.name for x in c.rglob("*.part*")], [])


@unittest.skipUnless(EXE, "vuole mtsrec.exe")
class Conti(unittest.TestCase):
    def test_timecode_di_tutti_i_formati(self):
        r = subprocess.run([EXE, "--prova-cadenze"], capture_output=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stdout[-1500:])


@unittest.skipUnless(EXE, "vuole mtsrec.exe")
class Avvio(unittest.TestCase):
    """Senza aprire nessun ingresso: vanno anche su un computer senza schede."""

    @classmethod
    def setUpClass(cls):
        cls.p = Programma(8822, [], atem="127.0.0.4")

    @classmethod
    def tearDownClass(cls):
        cls.p.butta()

    def test_1_secondo_registratore(self):
        """Esce dicendo perché, senza un errore di Windows (difetto 8)."""
        r = subprocess.run([EXE, "--senza-browser"], env=self.p.ambiente, stdin=subprocess.DEVNULL, capture_output=True, timeout=40,
                           cwd=self.p.base, encoding="utf-8", errors="replace")
        self.assertEqual(r.returncode, 1, r.stdout[-800:])
        self.assertIn("already", r.stdout + r.stderr)
        self.assertTrue(self.p.stato())

    def test_2_richieste_sbagliate(self):
        for x in ("/marker?testo=uno%01due", "/marker?testo=%ff%fe", "/cartelle?percorso=%ff%fe", "/cartelle?percorso=" + q("C:\\non esiste\\"),
                  "/crea?percorso=" + q("Q:\\non c'è") + "&nome=x", "/crea?percorso=%ff&nome=%fe", "/rec?armate=99", "/rec", "/stop", "/miniatura?n=99",
                  "/progetto?cartella=" + q("C:\\Windows"), "/progetto?cartella=%ff", "/apri-cartella?cartella=" + q("C:\\Windows"),
                  "/impostazioni?nome=%ff%fe&cartella=%c3%28", "/setup?salva=%ff", "/niente", "/marker?testo=" + "a" * 7000, "/%zz?%=%"):
            with self.subTest(richiesta=x[:60]):
                self.p.grezzo(x)
                self.p.stato()                      # viva, e lo stato è JSON valido
                json.loads((self.p.base / "mtsrec" / "impostazioni.json").read_text(encoding="utf-8"))
        self.assertEqual(self.p.chiedi("/progetto?cartella=" + q("C:\\Windows"))["errore"], "not a recording folder")

    def test_3_connessioni_vuote(self):
        """Il browser ne apre di vuote: non fanno aspettare le altre richieste."""
        aperte = [socket.create_connection(("127.0.0.1", self.p.porta)) for _ in range(6)]
        t = time.monotonic()
        self.p.stato()
        self.assertLess(time.monotonic() - t, 1)
        for s in aperte:
            s.close()

    def test_4_cartelle_con_accenti(self):
        nomi = self.p.chiedi("/cartelle?percorso=" + q(str(self.p.base)))
        self.assertIn("Però Łódź", json.dumps(nomi, ensure_ascii=False))

    def test_9_chiusura_durante_il_controllo(self):
        """Il System check prova il processore: chiudendo si ferma, non si aspetta la fine (difetto 8)."""
        self.p.chiedi("/analisi/avvia")
        self.p.aspetta(lambda: self.p.chiedi("/analisi")["in_corso"], 5)
        time.sleep(1.5)
        self.assertLess(self.p.spegni(), 6)
        self.assertEqual(self.p.p.returncode, 0)


def registro_dei_tagli(cartella):
    """Il numero di processo di registro_atem.py per quella registrazione."""
    r = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
                        "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }"], capture_output=True, stdin=subprocess.DEVNULL)
    for x in r.stdout.decode("utf-8", "replace").splitlines():
        # il nome della cartella ha gli accenti e PowerShell scrive nella sua code page: basta la cartella provvisoria
        if "registro_atem.py" in x and cartella.name in x:
            return int(x.split("\t")[0])


@unittest.skipUnless(EXE and len(PORTE) >= 2, "vuole mtsrec.exe e una DeckLink")
class Registra(unittest.TestCase):
    """Una registrazione vera, corta, con quello che può andare storto."""

    def test_diretta(self):
        with AtemFinto(ip="127.0.0.2", nomi={n: f"Kamera Ł{n}" for n in range(1, 9)}) as atem:
            p = Programma(8823, PORTE[:2], nome="Zażółć")
            self.addCleanup(p.butta)
            p.chiedi("/apri")
            p.aspetta(lambda: all(i["aperta"] for i in p.stato()["ingressi"] if i["porta"] in PORTE[:2]), 15)

            # il REC ferma il System check e parte (difetto 14)
            p.chiedi("/analisi/avvia")
            time.sleep(2)
            t = time.monotonic()
            self.assertNotIn("errore", p.rec(tracce={PORTE[0]: "Però sì", PORTE[1]: "Łukasz"}))
            s = p.fase("registra", 15)
            self.assertLess(time.monotonic() - t, 8)
            self.assertTrue(p.chiedi("/analisi")["interrotto"])
            c = Path(s["cartella"])
            self.assertEqual(c.name, "Zażółć")
            p.aspetta(lambda: (v := p.stato()["atem_vivo"]) and v["pronto"], 10)
            time.sleep(1)
            atem.taglia(2)

            # Windows non va in sospensione finché registra (difetto 6)
            b = ctypes.c_ulong(0)
            ctypes.windll.powrprof.CallNtPowerInformation(16, None, 0, ctypes.byref(b), 4)
            self.assertTrue(b.value & 1, f"nessuno tiene sveglio Windows: {b.value:#x}")

            # un marker arriva subito anche mentre un'altra richiesta lavora (difetto 7)
            lenta = socket.create_connection(("127.0.0.1", p.porta))
            lenta.sendall(f"GET /registrazioni?leggi=1&cartella={q(str(p.dest))} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            peggio = 0
            for k in range(20):
                t = time.monotonic()
                p.grezzo(f"/marker?testo={q('Però ' + str(k))}")
                peggio = max(peggio, time.monotonic() - t)
            lenta.close()
            self.assertLess(peggio, 0.3)

            # il registro dei tagli si ferma da solo: riparte, e i tagli dopo ci sono (difetto 2)
            pid = registro_dei_tagli(p.base)
            self.assertTrue(pid)
            os.kill(pid, 15)
            p.aspetta(lambda: p.stato()["registro_atem"]["rilanci"] >= 1, 10)
            p.aspetta(lambda: p.stato()["registro_atem"]["attivo"] and (v := p.stato()["atem_vivo"]) and v["pronto"], 10)
            time.sleep(1)
            atem.taglia(1)
            time.sleep(1)

            # l'ATEM si spegne, e quando torna è in onda un'altra camera (difetto 1)
            atem.spegni()
            time.sleep(4)
            atem.pgm = 2
            atem.accendi()
            p.aspetta(lambda: atem.agganci >= 1 and (v := p.stato()["atem_vivo"]) and v["pronto"] and not v["muto"] and v["pgm"] == 2, 15)
            time.sleep(1)
            atem.taglia(1)
            time.sleep(1.5)

            self.assertNotIn("errore", p.chiedi("/stop"))
            s = p.fase("ferma", 60)
            self.assertEqual(Path(s["progetto_cartella"]), c)
            self.assertEqual(s["persi"], 0)
            nomi = {x.name for x in c.iterdir()}
            for f in ("Però sì.mov", "Łukasz.mov", "Però sì.csv", "atem.jsonl", "registrazione.json", "tagli.csv"):
                self.assertIn(f, nomi)
            self.assertNotIn("RECORDING IN PROGRESS.txt", nomi)
            self.assertTrue(any(x.endswith(".fcpxml") for x in nomi), nomi)
            self.assertEqual((c / "marker.csv").read_text(encoding="utf-8-sig").count("Però "), 20)
            righe = (c / "tagli.csv").read_text(encoding="utf-8-sig").splitlines()[1:]
            sorgenti = [r.split(";")[3].strip('"') for r in righe]
            self.assertEqual(sorgenti, ["Kamera Ł1", "Kamera Ł2", "Kamera Ł1", "Kamera Ł2", "Kamera Ł1"], "\n".join(righe))
            if FFMPEG:
                a, b2 = pacchetti(c / "Però sì.mov"), pacchetti(c / "Łukasz.mov")
                self.assertGreater(a[0], 200)
                self.assertLessEqual(abs(a[0] - b2[0]), 1)
                self.assertEqual(intero(c / "Però sì.mov"), "")

            # Review: una registrazione senza il registro dell'ATEM si monta lo stesso (difetto 10)
            (c / "atem.jsonl").unlink()
            for f in c.glob("*.fcpxml"):
                f.unlink()
            r = subprocess.run([sys.executable, str(Path(EXE).parent / "script" / "progetto_da_registratore.py"), str(c), "--atem", "--senza-resolve"],
                               capture_output=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, env=dict(p.ambiente, PYTHONUTF8="1"))
            self.assertEqual(r.returncode, 0, r.stdout[-800:] + r.stderr[-800:])
            self.assertTrue(list(c.glob("*.fcpxml")))
            self.assertLess(p.spegni(), 8)
            self.assertEqual(p.p.returncode, 0, p.scritto()[-1500:])


def occupa(f, byte):
    """Un file grosso senza scriverlo: NTFS prende subito lo spazio, e il disco si riempie in un attimo."""
    with open(f, "wb") as x:
        x.truncate(byte)


@unittest.skipUnless(EXE and len(PORTE) >= 3, "vuole mtsrec.exe e una DeckLink")
class DiscoPieno(unittest.TestCase):
    def test_si_ferma_da_sola(self):
        """Col disco quasi pieno la registrazione si ferma da sola coi file chiusi, e un altro REC non parte (9.108)."""
        al_secondo = 36e6 / 8 * 1.02 + 2 * 3 * 48000 * 2            # una traccia a 36 Mbit coi suoi WAV
        soglia = int((shutil.disk_usage(tempfile.gettempdir()).free - 3e9) / al_secondo)
        p = Programma(8826, PORTE[2:3], ambiente=lambda x: {"MTSREC_STOP_DISCO": str(soglia)}, nome="Piena", atem="127.0.0.5")
        self.addCleanup(p.butta)
        p.chiedi("/apri")
        p.aspetta(lambda: all(i["aperta"] for i in p.stato()["ingressi"] if i["porta"] == PORTE[2]), 15)
        p.rec(tracce={PORTE[2]: "Uno"})
        c = Path(p.fase("registra", 15)["cartella"])
        time.sleep(4)
        self.assertEqual(p.stato()["fase"], "registra", "si è fermata con lo spazio che c'era")
        occupa(p.base / "zavorra", 6_000_000_000)
        s = p.fase("ferma", 25)
        self.assertTrue(s["disco"]["stop"])
        self.assertIn("less than one minute of space left", p.scritto())
        self.assertFalse((c / "RECORDING IN PROGRESS.txt").exists())
        self.assertTrue((c / "registrazione.json").exists())
        if FFMPEG:
            self.assertGreater(pacchetti(c / "Uno.mov")[0], 90)
            self.assertEqual(intero(c / "Uno.mov"), "")
        # Sotto il minuto non parte nemmeno con «Record anyway», e quando lo spazio torna sì
        p.rec(tracce={PORTE[2]: "Due"})
        p.aspetta(lambda: (x := p.stato())["fase"] == "ferma" and x["errore"], 15)
        self.assertIn("less than one minute", p.stato()["errore"])
        (p.base / "zavorra").unlink()
        p.rec(tracce={PORTE[2]: "Due"})
        self.assertFalse(p.fase("registra", 15)["disco"]["stop"])
        p.chiedi("/stop")
        p.fase("ferma", 30)
        p.spegni()


@unittest.skipUnless(EXE and len(PORTE) >= 3, "vuole mtsrec.exe e una DeckLink")
class Partenza(unittest.TestCase):
    def test_rosso_e_riparazione(self):
        """Il nome scelto resta anche dopo un controllo rosso (difetto 13), e un REC non aspetta la riparazione."""
        # la destinazione passata per una cartella di OneDrive: un controllo rosso, senza riempire un disco
        p = Programma(8824, PORTE[2:3], ambiente=lambda x: {"OneDrive": str(x.dest)}, avvio=False, nome="Recital", atem="127.0.0.4")
        self.addCleanup(p.butta)
        f = interrotta(p.dest / "Interrotta", vecchia=False) if FFMPEG else None
        nata = time.monotonic()
        p.accendi()
        p.chiedi("/apri")
        p.aspetta(lambda: all(i["aperta"] for i in p.stato()["ingressi"] if i["porta"] == PORTE[2]), 15)
        p.rec(tracce={PORTE[2]: "Uno"}, forza=False)
        p.aspetta(lambda: p.stato()["fase"] == "ferma" and p.stato()["errore"], 25)
        self.assertIn("rosso", [x["esito"] for x in p.stato()["controlli"]])
        self.assertFalse((p.dest / "Recital").exists(), "la partenza rifiutata ha lasciato la cartella vuota")
        self.assertEqual(p.stato()["impostazioni"]["nome"], "Recital")
        p.rec(tracce={PORTE[2]: "Uno"}, forza=True)
        s = p.fase("registra", 15)
        self.assertEqual(Path(s["cartella"]).name, "Recital")
        time.sleep(3)
        p.chiedi("/stop")
        s = p.fase("ferma", 60)
        # senza ATEM i file per il montaggio ci sono lo stesso (difetto 10)
        self.assertTrue(list((p.dest / "Recital").glob("*.fcpxml")), s["progetto"])
        if f:
            self.assertTrue((f.parent / "RECORDING IN PROGRESS.txt").exists())
            p.aspetta(lambda: not (f.parent / "RECORDING IN PROGRESS.txt").exists(), 60, 0.5)
            self.assertGreater(time.monotonic() - nata, 25)
            self.assertEqual(intero(f), "")
        self.assertLess(p.spegni(), 8)


if __name__ == "__main__":
    unittest.main()
