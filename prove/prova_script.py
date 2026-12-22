"""Le prove automatiche degli script: registrazioni finte e un ATEM finto (beta 15, sezione 9.107).

    python -m unittest discover -s prove -p "prova_*.py" -v

Ogni prova rifà un difetto trovato davvero, quasi tutti nella verifica della beta 14: qui si vede se torna.
Non serve nessun apparecchio e non si esce da questo computer. Gli script provati sono quelli del progetto,
o quelli della cartella in MTSREC_SCRIPT, per esempio quelli appena copiati nella cartella di compilazione.
"""
import contextlib, csv, io, json, os, re, socket, struct, subprocess, sys, tempfile, time, unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

QUI = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
SCRIPT = Path(os.environ.get("MTSREC_SCRIPT") or next(p for p in (QUI.parent / "script", QUI.parent.parent / "script") if p.is_dir()))
sys.path[:0] = [str(QUI), str(SCRIPT)]

import atem_finto
from atem_finto import AtemFinto
import cadenza, elenco_registrazioni, genera_fcpxml, genera_premiere, mappa_porte, progetto_da_registratore as progetto
import rapporto_prova, registro_atem, sessione_atem, stato_atem, tagli_da_atem
from cadenza import Cadenza

HEX = lambda c: (c[4:8].decode(), c[8:].hex())          # dal comando intero, coi suoi 8 byte di testa, al registro


def zitto():
    return contextlib.redirect_stdout(io.StringIO())


class Registrazione:
    """Una cartella come quella che scrive il registratore, senza i video: i MOV sono vuoti e quello che
    direbbero lo dice sonda()."""

    def __init__(self, cartella, modo="1080p25", tc="10:00:00:00", durata=1000, tracce=("Camera 1", "Camera 2", "Camera 3")):
        self.d = Path(cartella)
        self.d.mkdir(parents=True, exist_ok=True)
        self.cad = Cadenza.da_modo(modo)
        self.modo, self.tc, self.durata, self.tracce = modo, self.cad.da_testo(tc), durata, list(tracce)
        self.durate, self.rotte, self.canali = {}, set(), 2
        self.periodo = 1e9 / self.cad.fps
        self.righe = [{"inizio_epoch": 1.0, "inizio_perf_ns": 0, "ip": "127.0.0.1"}]
        for t in self.tracce:
            (self.d / f"{t}.mov").write_bytes(b"")
            with open(self.d / f"{t}.csv", "w", encoding="utf-8") as f:
                f.write("tc;segnale;tc_dal_segnale;stream_us;hw_us;ritardo_us;coda_scheda;audio;esito\n")
                for k in range(durata):
                    f.write(f'"{self.cad.testo((self.tc + k) % self.cad.giorno)}";1;1;0;{round((k * self.periodo + 1e6) / 1000)};0;0;1920;scritto\n')
        (self.d / "registrazione.json").write_text(json.dumps({
            "modo": modo, "inizio": self.cad.testo(self.tc), "fine": self.cad.testo((self.tc + durata) % self.cad.giorno),
            "tracce": [{"file": t, "porta": f"DeckLink {k}"} for k, t in enumerate(self.tracce, 1)]}), encoding="utf-8")
        (self.d / "porte.json").write_text(json.dumps({"porte": {f"DeckLink {k}": {"aux": k} for k in range(1, len(self.tracce) + 1)}}), encoding="utf-8")
        self.stato_iniziale()

    def scrivi(self, fr, *comandi, ritardo_ms=2):
        """I comandi arrivati nel fotogramma fr della registrazione."""
        t = round(fr * self.periodo + ritardo_ms * 1e6 + 1e6)
        for c in comandi:
            nome, dati = HEX(c)
            self.righe.append({"perf_ns": t, "cmd": nome, "hex": dati})

    def stato_iniziale(self, pgm=1, pvw=2, nomi=None):
        for n, nome in (nomi or {1: "Camera 1", 2: "Camera 2", 3: "Camera 3"}).items():
            self.scrivi(-50, atem_finto.ingresso(n, nome))
        for n in range(1, 4):
            self.scrivi(-50, atem_finto.comando("AuxS", struct.pack(">BBH", n - 1, 0, n)))
        self.scrivi(-50, atem_finto.comando("TrSS", bytes([0, 0, 1, 0])), atem_finto.prgi(pgm), atem_finto.prvi(pvw),
                    atem_finto.comando("InCm", b"\1\0\0\0"))

    def tempo(self, fr):
        e = self.cad.testo((self.tc + fr) % self.cad.giorno).replace(";", ":").split(":")
        f = int(e[3]) // (2 if self.cad.fps > 45 else 1)              # l'ATEM conta un fotogramma su due sopra i 30
        return atem_finto.comando("Time", bytes([int(e[0]), int(e[1]), int(e[2]), f, 0, 0, 0, 0]))

    def tagli(self, *eventi):
        """(fotogramma, comando, comando…). Il Time arriva ogni mezzo secondo, da solo."""
        tutti = [(fr, c) for fr, *c in eventi] + [(fr, [self.tempo(fr)]) for fr in range(0, self.durata + 100, round(self.cad.fps / 2) * 2 // 2 or 1)
                                                 if fr % 2 == 0]
        for fr, comandi in sorted(tutti, key=lambda x: x[0]):
            self.scrivi(fr, *comandi)
        return self

    def salva(self, coda=""):
        (self.d / "atem.jsonl").write_text("\n".join(json.dumps(r) for r in self.righe) + "\n" + coda, encoding="utf-8")
        return self

    def sonda(self, p):
        nome = Path(p).stem
        if nome in self.rotte:
            raise RuntimeError("moov atom not found")
        return self.durate.get(nome + "@tc", self.tc), self.durate.get(nome, self.durata), self.canali

    def crea(self, *opzioni):
        """Il progetto senza Resolve: FCPXML, XML ed EDL. Restituisce la riga per la pagina."""
        ap = mock.Mock(atem=True, sorgenti="", hyperdeck_clip=None, senza_resolve=True, tagli_finti=0, progetto=None, drp=None)
        progetto.AVVISI.clear()
        progetto.SCRITTI.clear()
        with mock.patch.object(progetto, "sonda", self.sonda), mock.patch.object(progetto, "REGISTRATORE", None), zitto():
            return progetto.crea(ap, self.d)

    def tabella(self):
        with open(self.d / "tagli.csv", encoding="utf-8", newline="") as f:
            return list(csv.reader(f, delimiter=";"))[1:]

    def clip(self):
        """I pezzi della timeline FCPXML: [(inizio, durata, angolo)], in fotogrammi."""
        r = ET.parse(self.d / "Edit - ATEM cuts.fcpxml").getroot()
        spina = r.find(".//sequence/spine")
        fr = lambda t: round(eval(t.rstrip("s"), {}) * self.cad.fps) if t else 0
        primo = None
        out = []
        for c in spina.findall("mc-clip"):
            o = fr(c.get("offset"))
            primo = o if primo is None else primo
            angolo = next((x.get("angleID") for x in c.findall("mc-source") if x.get("srcEnable") in ("all", "video", None)), "")
            out.append((o - primo, fr(c.get("duration")), angolo))
        return out, fr(r.find(".//sequence").get("duration"))


class ConCartella(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory(prefix="mtsrec prova ")
        self.addCleanup(self._t.cleanup)
        self.d = Path(self._t.name)

    def reg(self, nome="reg", **k):
        return Registrazione(self.d / nome, **k)


# ---------------------------------------------------------------------------------------------- i tagli
P, V, T = atem_finto.prgi, atem_finto.prvi, atem_finto.trps


class Tagli(ConCartella):
    def test_di_giorno(self):
        r = self.reg().tagli((125, P(2)), (500, P(3)), (750, P(1))).salva()
        r.crea()
        self.assertEqual([(x[1], x[4]) for x in r.tabella()],
                         [("start", "Camera 1.mov"), ("cut", "Camera 2.mov"), ("cut", "Camera 3.mov"), ("cut", "Camera 1.mov")])
        self.assertEqual(r.clip()[0], [(0, 127, "angolo-1"), (127, 375, "angolo-2"), (502, 250, "angolo-3"), (752, 248, "angolo-1")])

    def test_passa_la_mezzanotte(self):
        giorno = self.reg("giorno").tagli((125, P(2)), (500, P(3)), (750, P(1))).salva()
        notte = self.reg("notte", tc="23:59:50:00").tagli((125, P(2)), (500, P(3)), (750, P(1))).salva()
        giorno.crea(), notte.crea()
        self.assertEqual(notte.clip(), giorno.clip())
        self.assertEqual(notte.tabella()[2][0], "00:00:10:02")

    def test_registro_troncato(self):
        """Corrente saltata: l'ultima riga è a metà, e in mezzo c'è anche una riga di byte senza senso."""
        r = self.reg().tagli((125, P(2)), (500, P(3)))
        r.righe.insert(20, "rovinata")
        r.salva('{"perf_ns": 1200000000, "cmd": "Ti')
        with contextlib.redirect_stderr(io.StringIO()):
            r.crea()
        self.assertEqual([x[1] for x in r.tabella()], ["start", "cut", "cut"])

    def test_transizione_annullata(self):
        """La leva mossa e riportata indietro: in onda c'è ancora la camera di prima."""
        r = self.reg().tagli((125, T(1, 24, 400)), (150, T(0, 0)), (500, P(3))).salva()
        r.crea()
        self.assertEqual([(x[1], x[3]) for x in r.tabella()], [("start", "Camera 1"), ("cut", "Camera 3")])

    def test_dissolvenza_a_25(self):
        r = self.reg().tagli((125, T(1, 24, 400)), (149, P(2), V(1), T(0, 0))).salva()
        r.crea()
        self.assertEqual(r.tabella()[1][1:3], ["mix", "25"])

    def test_dissolvenza_a_59_94(self):
        """L'ATEM dichiara 30 fotogrammi e la dissolvenza ne dura 60: misurato sui registri di un tester."""
        r = self.reg(modo="1080p59.94", durata=1200).tagli((300, T(1, 29, 166)), (359, P(2), V(1), T(0, 0))).salva()
        r.crea()
        self.assertEqual(r.tabella()[1][1:3], ["mix", "60"])

    def test_nota_solo_se_insolita(self):
        """A 59,94 ogni stacco riceveva «network and frames disagree», anche quando la differenza è quella di sempre."""
        r = self.reg(modo="1080p59.94", tc="10:00:00;00", durata=1200)
        r.tagli((181, P(2)), (301, P(3)), (421, P(1)), (541, P(2)), (661, P(3))).salva()
        r.crea()
        self.assertNotIn("disagree", (r.d / "Edit - ATEM cuts.fcpxml").read_text(encoding="utf-8"))
        nota = lambda *s: [{"nota": f"⚠ network and frames disagree: {x:+d}" if x else ""} for x in s]
        for fps, scarti, restano in (("1080p59.94", (-1, -2, -1, 0, -1), 0), ("1080p59.94", (-1, -1, -5), 1), ("1080p50", (0, 0, 4), 1),
                                     ("1080p59.94", (-6, -6, -6), 3), ("1080p25", (-1, -1), 2)):
            t = nota(*scarti)
            tagli_da_atem.solo_insoliti(t, Cadenza.da_modo(fps))
            self.assertEqual(sum("disagree" in x["nota"] for x in t), restano, (fps, scarti))

    def test_senza_timecode_dal_cavo(self):
        """Nessuna traccia col RP188: i file portano l'ora del computer e l'ATEM la sua. Fino alla beta 15 del 22
        dicembre i tagli cadevano fuori dalla registrazione e sparivano, senza un avviso (sezione 9.108)."""
        for quale, segnale in (("indietro", "0"), ("avanti", "1")):
            r = self.reg(quale, tc="23:59:50:00")
            for t in r.tracce:                                       # il timecode non arriva dal segnale
                f = r.d / f"{t}.csv"
                f.write_text(f.read_text(encoding="utf-8").replace('";1;1;0;', f'";{segnale};0;0;'), encoding="utf-8")
            file, r.tc = r.tc, r.cad.da_testo("00:04:51:12" if quale == "indietro" else "11:30:00:07")
            r.tagli((125, P(2)), (300, T(1, 24, 400)), (324, P(3), V(1), T(0, 0)), (600, P(1))).salva()
            r.tc = file
            r.crea()
            t = r.tabella()
            self.assertEqual([x[1] for x in t], ["start", "cut", "mix", "cut"], t)
            self.assertEqual([x[3] for x in t], ["Camera 1", "Camera 2", "Camera 3", "Camera 1"], t)
            self.assertEqual(t[1][0], "23:59:55:02")
            self.assertNotIn("disagree", (r.d / "Edit - ATEM cuts.fcpxml").read_text(encoding="utf-8"))

    def test_leva_a_mano(self):
        """La leva portata in fondo a mano in tre secondi: la durata è quella vera e non quella impostata."""
        r = self.reg().tagli((125, T(1, 24, 100)), (200, P(2), V(1), T(0, 0))).salva()
        r.crea()
        self.assertEqual(r.tabella()[1][1:3], ["mix", "76"])

    def test_preview_cambiato_durante_il_mix(self):
        r = self.reg().tagli((125, T(1, 24, 400)), (149, P(3), V(1), T(0, 0))).salva()
        r.crea()
        self.assertEqual(r.tabella()[1][3], "Camera 3")

    def test_stop_a_dissolvenza_in_corso(self):
        """Fino alla beta 14 usciva una clip di durata negativa."""
        r = self.reg().tagli((125, P(2)), (990, T(1, 24, 400))).salva()
        r.crea()
        clip, durata = r.clip()
        self.assertTrue(all(d > 0 for _, d, _ in clip), clip)
        self.assertEqual(durata, 1000)

    def test_due_cambi_sullo_stesso_fotogramma(self):
        r = self.reg().tagli((125, P(2)), (125, P(3)), (500, P(1))).salva()
        r.crea()
        self.assertEqual([x[3] for x in r.tabella()], ["Camera 1", "Camera 3", "Camera 1"])

    def test_altre_transizioni_restano_dissolvenze(self):
        """Dip, tendina, DVE e stinger: dissolvenza con una nota (Andrea, 22 dicembre 2026)."""
        for stile in (1, 2, 3, 4):
            r = self.reg(f"stile {stile}").tagli((100, atem_finto.comando("TrSS", bytes([0, stile, 1, 0]))),
                                                 (125, T(1, 24, 400)), (149, P(2), V(1), T(0, 0))).salva()
            tagli, _, _ = tagli_da_atem.leggi(r.d / "atem.jsonl", r.cad)
            self.assertEqual(tagli[0]["tipo"], "mix")
            self.assertIn("transition, edited as mix", tagli[0]["nota"])

    def test_riaggancio(self):
        """L'ATEM tace e torna con un'altra camera in onda: è un taglio, segnato come incerto."""
        r = self.reg().tagli((125, P(2)))
        r.righe.append({"perf_ns": round(400 * r.periodo), "riaggancio": 1})
        r.stato_iniziale(pgm=3)
        for x in r.righe[-12:]:
            if "cmd" in x and x["perf_ns"] < 0:
                x["perf_ns"] = round(420 * r.periodo)
        r.righe = r.righe[:1] + sorted(r.righe[1:], key=lambda x: x["perf_ns"])
        r.salva()
        tagli, _, _ = tagli_da_atem.leggi(r.d / "atem.jsonl", r.cad)
        self.assertEqual([t["sorgente"] for t in tagli], [2, 3])
        self.assertIn("not answering", tagli[1]["nota"])

    def test_drop_frame(self):
        r = self.reg(modo="1080p29.97", tc="10:00:50;00", durata=900).tagli((300, P(2)), (600, P(3))).salva()
        r.crea()
        self.assertEqual(r.clip()[0], [(0, 302, "angolo-1"), (302, 300, "angolo-2"), (602, 298, "angolo-3")])


# -------------------------------------------------------------------------------------- il progetto
class Progetto(ConCartella):
    def test_marker_e_tracce_dopo_la_m(self):
        """marker.csv preso per una traccia fermava tutto quando i nomi venivano dopo «marker» in ordine alfabetico."""
        r = self.reg(tracce=("Palco", "Pubblico", "Regia"))
        (r.d / "marker.csv").write_text('timecode;colour;duration;source;text\n"10:00:05:00";Red;1;page;Applauso\n', encoding="utf-8")
        r.tagli((125, P(2))).salva()
        r.crea()
        self.assertEqual(len(r.tabella()), 2)
        self.assertTrue((r.d / "Marker.edl").exists())

    def test_senza_atem(self):
        """Senza registro dell'ATEM nascono lo stesso la multicamera e i file per il montaggio."""
        r = self.reg()
        testo = r.crea()
        self.assertIn("no cuts", testo)
        self.assertEqual(r.clip(), ([(0, 1000, "angolo-1")], 1000))
        for f in ("Edit - ATEM cuts - Premiere.xml", "Edit - ATEM cuts.edl"):
            self.assertTrue((r.d / f).exists())

    def test_atem_senza_timecode(self):
        r = self.reg()
        r.scrivi(125, P(2))
        r.salva()
        self.assertIn("no timecode", r.crea())

    def test_un_mov_rovinato(self):
        r = self.reg().tagli((125, P(2)), (500, P(3))).salva()
        r.rotte = {"Camera 2"}
        self.assertIn("Camera 2.mov could not be read", r.crea())
        self.assertEqual(r.tabella()[-1][4], "Camera 3.mov")

    def test_una_traccia_piu_corta(self):
        """Una scheda che si ferma a metà non deve togliere i tagli di tutte le altre."""
        r = self.reg().tagli((125, P(2)), (500, P(3)), (750, P(1))).salva()
        r.durate["Camera 2"] = 300
        r.crea()
        self.assertEqual(len(r.tabella()), 4)
        self.assertEqual(r.clip()[1], 1000)

    def test_clip_hyperdeck_piu_lunga(self):
        """Una clip andata avanti un'ora dopo lo STOP allungava la timeline di un'ora."""
        r = self.reg().tagli((125, P(2)), (500, P(4))).salva()
        (r.d / "HyperDeck_0001.mov").write_bytes(b"")
        clip = self.d / "hd"
        clip.mkdir()
        (r.d / "HyperDeck_0001.mov").rename(clip / "HyperDeck_0001.mov")
        (r.d / "hyperdeck.json").write_text(json.dumps({"cartella": str(clip), "abbinamenti": "HyperDeck_0001.mov=4"}), encoding="utf-8")
        r.durate["HyperDeck_0001"] = 91000
        r.crea()
        self.assertEqual(r.clip()[1], 1000)
        self.assertEqual(r.tabella()[-1][4], "HyperDeck_0001.mov")

    def test_registrazione_json_rovinato(self):
        r = self.reg().tagli((125, P(2))).salva()
        (r.d / "registrazione.json").write_text('{"modo": "1080p25", "tracce": [{"file"', encoding="utf-8")
        r.crea()
        self.assertEqual(len(r.tabella()), 2)

    def test_punto_e_virgola_nel_nome(self):
        r = self.reg()
        r.stato_iniziale(nomi={1: "Camera 1", 2: "Luca; violino", 3: "Camera 3"})
        r.tagli((125, P(2))).salva()
        r.crea()
        self.assertEqual(r.tabella()[1][3:], ["Luca; violino", "Camera 2.mov"])

    def test_aux_cambiata(self):
        r = self.reg().tagli((125, P(2)), (300, atem_finto.comando("AuxS", struct.pack(">BBH", 1, 0, 3)))).salva()
        self.assertIn("AUX 2 was switched", r.crea())

    def test_canali_audio(self):
        for canali in (2, 8, 16):
            r = self.reg(f"audio {canali}").tagli((125, P(2))).salva()
            r.canali = canali
            r.crea()
            x = (r.d / "Edit - ATEM cuts.fcpxml").read_text(encoding="utf-8")
            y = ET.parse(r.d / "Edit - ATEM cuts - Premiere.xml").getroot()
            self.assertNotIn('hasAudio="0"', x)                      # la timeline in Resolve usciva muta
            self.assertEqual(re.findall(r'audioChannels="(\d+)"', x), [str(canali)] * 3)
            self.assertEqual(x.count('srcCh="1, 2" outCh="L, R"'), 3 if canali > 2 else 0)
            self.assertEqual(len(y.find(".//clipitem/file/media").findall("audio")), canali)

    def test_file_senza_audio(self):
        r = self.reg().tagli((125, P(2))).salva()
        r.canali = 0
        r.crea()
        x = (r.d / "Edit - ATEM cuts.fcpxml").read_text(encoding="utf-8")
        self.assertEqual(x.count('hasAudio="0"'), 3)
        self.assertNotIn("<audio", x)

    def test_edl_e_premiere_hanno_gli_stessi_pezzi(self):
        r = self.reg().tagli((125, P(2)), (500, T(1, 24, 400)), (524, P(3), V(2), T(0, 0))).salva()
        r.crea()
        edl = (r.d / "Edit - ATEM cuts.edl").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"^\d{3} .* C ", edl, re.M)) >= 2, True)
        self.assertRegex(edl, r"(?m)^\d{3}  CAM03 +V +D +025 ")
        xml = ET.parse(r.d / "Edit - ATEM cuts - Premiere.xml").getroot()
        self.assertEqual(len(xml.findall(".//video/track/clipitem")), 3)


# ------------------------------------------------------------------------------- la rete con l'ATEM
class Pacchetti(unittest.TestCase):
    def dato(self, numero, *c):
        return atem_finto.pacchetto(0x01, 0x8001, 0, numero, b"".join(c))

    def ricevitore(self):
        r = sessione_atem.Ricevitore()
        self.assertEqual(r.prendi(atem_finto.pacchetto(0x02, 0x8001, 0, 0, bytes([2] + [0] * 7)))[0], sessione_atem.SALUTATO)
        return r

    def test_si_conferma_solo_in_ordine(self):
        r = self.ricevitore()
        self.assertEqual(r.prendi(self.dato(1, P(1)))[0], sessione_atem.PRESO)
        cosa, conferma, comandi = r.prendi(self.dato(3, P(3)))
        self.assertEqual((cosa, conferma, comandi), (sessione_atem.BUCO, None, []))
        self.assertEqual(r.prendi(self.dato(2, P(2)))[2], [("PrgI", b"\0\0\0\2")])
        self.assertEqual(r.prendi(self.dato(3, P(3)))[0], sessione_atem.PRESO)
        self.assertEqual(r.prendi(self.dato(2, P(2)))[0], sessione_atem.DOPPIO)

    def test_giro_dei_numeri(self):
        r = self.ricevitore()
        r.preso = 0x7FFF
        self.assertEqual(r.prendi(self.dato(0, P(1)))[0], sessione_atem.PRESO)

    def test_pacchetti_storti(self):
        r = self.ricevitore()
        for d in (b"", b"\x08", b"\xff" * 5, b"\x08\x40" + b"\0" * 8 + b"\0\1" + b"\0\4PrgI", os.urandom(40)):
            r.prendi(d)


class Rete(ConCartella):
    def test_nome_perso_e_rimandato(self):
        """Un pacchetto perso nello stato iniziale: fino alla beta 14 mancava un nome, o il formato video."""
        for perso in range(1, 20):
            with AtemFinto(nomi={n: "Łukasz" if n == 3 else f"Camera {n}" for n in range(1, 9)}, perdi={perso}):
                s = mappa_porte.Atem("127.0.0.1")
                s.chiudi()
            self.assertEqual((len(s.nomi), s.nomi[3], len(s.aux)), (8, "Łukasz", 8), f"perso il pacchetto {perso}")

    def test_formato_perso(self):
        with AtemFinto(perdi={1}, video_mode=12):
            s = stato_atem.Sessione("127.0.0.1")
            s.chiudi()
        self.assertEqual(stato_atem.VIDEO_MODE[s.stato["video_mode"]], "1080p50")

    def test_atem_spento(self):
        t = time.monotonic()
        with self.assertRaises(sessione_atem.NonRisponde):
            mappa_porte.Atem("127.0.0.1")
        self.assertLess(time.monotonic() - t, mappa_porte.ATTESA_ATEM + 1)

    def test_comando_confermato(self):
        with AtemFinto() as a:
            s = mappa_porte.Atem("127.0.0.1")
            self.assertTrue(s.aux_su(3, 1000))
            s.chiudi()
            self.assertEqual(a.aux[3], 1000)


class Registro(ConCartella):
    """registro_atem.py come lo lancia il registratore: un processo a parte, fermato chiudendo lo standard input."""

    def avvia(self, *altri, modo="1080p25"):
        d = self.d
        self.p = subprocess.Popen([sys.executable, "-B", str(SCRIPT / "registro_atem.py"), "--ip", "127.0.0.1", "--modo", modo,
                                   "--vivo", str(d / "vivo.json"), "--tagli", str(d / "atem-tagli.json"), *altri],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(lambda p=self.p: (p.poll() is None and p.kill(), p.stdout.close(), p.stdin.close(), p.wait()))
        return self.p

    def registra(self, **k):
        return self.avvia("--uscita", str(self.d / "atem.jsonl"), **k)

    def ferma(self):
        self.p.stdin.close()
        self.p.wait(10)
        return self.p.stdout.read().decode("utf-8", "replace")

    def aspetta(self, cosa, secondi=8):
        t = time.monotonic()
        while time.monotonic() - t < secondi:
            if cosa():
                return True
            time.sleep(0.05)
        return False

    def vivo(self):
        try:
            return json.loads((self.d / "vivo.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def scritti(self):
        try:
            return json.loads((self.d / "atem-tagli.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"tagli": []}

    def letti(self):
        with contextlib.redirect_stderr(io.StringIO()):
            return tagli_da_atem.leggi(self.d / "atem.jsonl")[0]

    def test_atem_che_si_riavvia(self):
        """Il difetto 2 della beta 14: al primo errore di rete il registro moriva fino alla fine della registrazione."""
        with AtemFinto() as a:
            self.registra()
            self.assertTrue(self.aspetta(lambda: self.vivo().get("pronto")))
            a.taglia(2)
            self.assertTrue(self.aspetta(lambda: len(self.scritti()["tagli"]) == 1))
            a.spegni()
            self.assertTrue(self.aspetta(lambda: self.vivo().get("muto")), "la pagina deve sapere che l'ATEM tace")
            self.assertIsNone(self.p.poll(), "il registro si è fermato")
            a.pgm = 3
            a.accendi()
            self.assertTrue(self.aspetta(lambda: not self.vivo().get("muto") and self.vivo().get("pgm") == 3))
            a.taglia(4)
            self.assertTrue(self.aspetta(lambda: len(self.scritti()["tagli"]) == 3))
            time.sleep(0.6)
        self.ferma()
        self.assertEqual([t["sorgente"] for t in self.letti()], [2, 3, 4])

    def test_ucciso_e_rilanciato(self):
        with AtemFinto() as a:
            self.registra()
            self.assertTrue(self.aspetta(lambda: self.vivo().get("pronto")))
            a.taglia(2)
            self.assertTrue(self.aspetta(lambda: len(self.scritti()["tagli"]) == 1))
            time.sleep(0.4)
            self.p.kill()
            self.p.wait()
            a.pgm = 3
            self.registra()
            self.assertTrue(self.aspetta(lambda: self.vivo().get("pgm") == 3))
            a.taglia(1)
            self.assertTrue(self.aspetta(lambda: [t["s"] for t in self.scritti()["tagli"]] == [2, 3, 1]), self.scritti())
            time.sleep(0.6)
        self.ferma()
        self.assertEqual([t["sorgente"] for t in self.letti()], [2, 3, 1])

    def test_dissolvenze_dal_vivo(self):
        with AtemFinto() as a:
            self.registra()
            self.assertTrue(self.aspetta(lambda: self.vivo().get("pronto")))
            a.dissolvi(2, 25)
            a.manda(T(1, 24, 300), a.tempo())           # la leva mossa e riportata indietro
            time.sleep(0.3)
            a.manda(T(0, 0), a.tempo())
            self.assertTrue(self.aspetta(lambda: self.vivo().get("mix_n") == 1 and not self.vivo().get("mix")))
            time.sleep(0.6)
        self.ferma()
        vivi = self.scritti()["tagli"]
        self.assertEqual([(t["tipo"], t["s"]) for t in vivi], [("mix", 2)])
        self.assertAlmostEqual(vivi[0]["d"], 25, delta=2)
        self.assertEqual([(t["tipo"], t["sorgente"]) for t in self.letti()], [("mix", 2)])

    def test_file_occupato(self):
        """Un antivirus tiene aperto il file dello stato: si riprova, il registro va avanti."""
        with AtemFinto() as a:
            self.registra()
            self.assertTrue(self.aspetta(lambda: self.vivo().get("pronto")))
            if sys.platform == "win32":
                import ctypes
                k = ctypes.windll.kernel32
                k.CreateFileW.restype = ctypes.c_void_p
                h = [k.CreateFileW(str(self.d / f), 0x80000000, 1, None, 3, 0, None) for f in ("vivo.json", "atem-tagli.json")]
                a.taglia(2)
                time.sleep(1.0)
                self.assertIsNone(self.p.poll())
                for x in h:
                    k.CloseHandle(ctypes.c_void_p(x))
            self.assertTrue(self.aspetta(lambda: len(self.scritti()["tagli"]) == 1))
        self.ferma()

    def test_da_fermo_esce_se_tace(self):
        """In ascolto, senza registrare, lo script esce e il registratore lo rilancia."""
        with AtemFinto() as a:
            self.avvia()
            self.assertTrue(self.aspetta(lambda: self.vivo().get("pronto")))
            a.muto = True
            self.assertEqual(self.p.wait(10), 2)
        self.assertTrue(self.vivo()["muto"])


# -------------------------------------------------------------------------- Review e rapporto di prova
class Elenco(ConCartella):
    def leggi(self):
        b = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with contextlib.redirect_stdout(b), mock.patch.object(sys, "argv", ["x", "--cartella", str(self.d)]):
            elenco_registrazioni.main()
        b.flush()
        return {x["nome"]: x for x in json.loads(b.buffer.getvalue())["registrazioni"]}

    def test_una_rovinata_non_nasconde_le_altre(self):
        self.reg("buona").tagli((125, P(2))).salva().crea()
        for nome, testo in (("troncata", '{"modo": "1080p25", "tra'), ("vuota", ""), ("lista", "[1, 2]"),
                            ("tracce storte", '{"modo": "1080p25", "tracce": ["a", null, 3]}'), ("senza tracce", '{"tracce": null}'),
                            ("formato ignoto", '{"modo": "4320p25", "inizio": "x", "fine": 4}')):
            r = self.reg(nome)
            (r.d / "registrazione.json").write_text(testo, encoding="utf-8")
        r = self.reg("tagli storti")
        (r.d / "atem-tagli.json").write_text('{"tagli": [1]}', encoding="utf-8")
        (r.d / "atem.jsonl").write_text('{"inizio_epoch": "ieri"}\n', encoding="utf-8")
        e = self.leggi()
        self.assertEqual(len(e), 8)
        self.assertNotIn("rovinata", e["buona"])
        self.assertIn("rovinata", e["troncata"])
        self.assertEqual((e["buona"]["tagli"], e["buona"]["tracce"]), (1, 3))

    def test_conta_i_tagli_dal_csv(self):
        r = self.reg("drop", modo="1080p59.94").tagli((120, P(2)), (300, T(1, 29, 166)), (359, P(3), V(2), T(0, 0))).salva()
        r.crea()
        e = self.leggi()["drop"]
        self.assertEqual((e["tagli"], e["dissolvenze"]), (1, 1))


class Rapporto(ConCartella):
    SEGRETI = ["Rossella Verdini", "Ospite Bianchi", "Gala Fondazione Segreta", "entra il presidente", "192.168.77.3", "Violino solista"]

    def test_niente_nomi(self):
        dati = self.d / "mtsrec"
        (dati / "logs").mkdir(parents=True)
        dest = self.d / "Clienti"
        r = Registrazione(dest / "Gala Fondazione Segreta", tracce=("Rossella Verdini", "Camera 2", "Camera 3"))
        r.stato_iniziale(nomi={1: "Rossella Verdini", 2: "Ospite Bianchi", 3: "Camera 3"})
        r.tagli((125, P(2))).salva().crea()
        (r.d / "atem-tagli.json").write_text(json.dumps({"tagli": [], "nomi": {"1": "Rossella Verdini", "2": "Ospite Bianchi", "4": "Violino solista"}}), encoding="utf-8")
        (r.d / "marker.csv").write_text('timecode;colour;duration;source;text\n"10:00:05:00";Red;1;page;entra il presidente\n', encoding="utf-8")
        (dati / "impostazioni.json").write_text(json.dumps({"cartella": str(dest), "modo": "1080p25", "atem": "192.168.77.3"}), encoding="utf-8")
        (dati / "porte.json").write_text(json.dumps({"atem": "192.168.77.3", "porte": {"DeckLink 1": {"aux": 1}},
                                                     "aux_allora": {"1": {"sorgente": 1, "nome": "Rossella Verdini"}}}), encoding="utf-8")
        (dati / "logs" / "mtsrec 2026-12-08 11-00-00 1.log").write_text(
            "11:00:01.000  AUX  1 (Rossella Verdini): DeckLink 1\n"
            "11:00:02.000    DeckLink 1 ← AUX 1 ← Rossella Verdini  (no signal now: kept from the previous map)\n"
            "11:00:03.000    DeckLink 2 ← AUX 2 ← Ospite Bianchi\n"
            '11:00:04.000    marker 1 at 10:00:05:00, Red "entra il presidente"\n'
            '11:00:05.000  interrupted recording "Gala Fondazione Segreta": repairing it\n'
            "11:00:06.000  Violino solista.mov: intact, 1000 frames\n"
            "11:00:07.000  ⚠ inputs losing frames: 1 of 3 inputs\n", encoding="utf-8")
        with mock.patch.object(rapporto_prova, "DATI", dati), zitto():
            _, _, testo, file = rapporto_prova.componi("prova", "")
        tutto = testo + "\n".join(file.values())
        for s in self.SEGRETI:
            self.assertNotIn(s.lower(), tutto.lower())
        self.assertIn("AUX  1: DeckLink 1", tutto)
        self.assertIn("inputs losing frames", tutto)
        self.assertIn("Camera 3", file["log/session 1.log"] + "Camera 3")      # i nomi di fabbrica possono restare

    def test_registrazione_rovinata(self):
        dati = self.d / "mtsrec"
        dati.mkdir()
        dest = self.d / "dest"
        Registrazione(dest / "buona").tagli((125, P(2))).salva()
        (Registrazione(dest / "rotta").d / "registrazione.json").write_text('{"modo', encoding="utf-8")
        (dati / "impostazioni.json").write_text(json.dumps({"cartella": str(dest)}), encoding="utf-8")
        with mock.patch.object(rapporto_prova, "DATI", dati), zitto():
            testo = rapporto_prova.componi("prova", "")[2]
        self.assertIn("RECORDING 2", testo)
        self.assertIn("cannot be read", testo)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    unittest.main(verbosity=2)
