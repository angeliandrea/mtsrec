"""Dalla cartella di una registrazione di mtsrec crea il progetto Resolve ed esporta il .drp.

Nel progetto: i file, la clip multicamera per timecode e la timeline coi tagli.
Tutti i file di mtsrec cominciano dallo stesso timecode (sezione 9.51), quindi gli
angoli della multicamera sono allineati senza sfasamenti.

Uso:
  py -3.13 progetto_da_registratore.py <cartella> --atem --sorgenti "1=CAM 1;2=CAM 2" [--hyperdeck-clip file.mov]
  py -3.13 progetto_da_registratore.py <cartella> --tagli-finti 4 [--progetto "Nome"] [--drp file.drp]

--atem           i tagli veri, dal registro atem.jsonl che il registratore scrive con --atem
                 (tagli_da_atem.py, regola del +2 della sezione 9.48). La timeline parte dal
                 timecode della registrazione, cioè quello dell'ATEM
--sorgenti       quale traccia registra quale ingresso dell'ATEM: «numero=pezzo del nome del file».
                 Un ingresso senza traccia va sull'angolo del programma, se c'è, con un marker.
                 Senza, le sorgenti si ricavano da porte.json, la mappa delle porte che il registratore
                 copia nella cartella (mappa_porte.py, sezione 9.58), e dalle aux in atem.jsonl; la
                 traccia che registra il programma del M/E 1 diventa l'angolo del programma
--hyperdeck-clip la clip dell'HyperDeck scaricata dalla scheda: diventa l'angolo del programma,
                 allineata per timecode
hyperdeck.json   se c'è nella cartella (lo scrive il pannello «HyperDeck clips…» della pagina, sezione 9.72),
                 le clip degli HyperDeck abbinate agli ingressi dell'ATEM entrano come angoli in più: le
                 tracce DeckLink hanno la precedenza, e dove una clip non copre un pezzo si usa il programma
--tagli-finti N  per provare senza ATEM: un taglio ogni N secondi, a giro sulle tracce, una
                 dissolvenza ogni cinque. Il nome della timeline lo dichiara.

I marker dati durante la registrazione (marker.csv) vanno sulla timeline col loro colore e
anche in Marker.edl, che Resolve importa sulla timeline pure senza il .drp.

Per Premiere Pro, che l'FCPXML non lo legge, accanto escono anche un Final Cut Pro 7 XML
(«… - Premiere.xml») e un EDL con gli stessi tagli e dissolvenze e l'audio che segue il video (genera_premiere.py). Escono prima
di collegarsi a Resolve, quindi ci sono anche con --senza-resolve o se Resolve non risponde.

Resolve va con lo scripting esterno su Locale; Python 3.13, vedi crea_progetto_resolve.py. Se è chiuso
lo script lo apre e aspetta che sia pronto (16 novembre 2026: allo STOP Resolve era chiuso, il progetto
non nasceva e la pagina restava su «in costruzione»).

L'esito va in progetto.json nella cartella della registrazione, riuscito o no: il registratore lo legge
e la pagina lo mostra. Con --dal-registratore, che è come lo lancia il registratore nella sua finestra,
se qualcosa va storto la finestra resta aperta col motivo finché non si preme Invio.
"""
import argparse, csv, json, re, subprocess, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from crea_progetto_resolve import collega_resolve, crea_in_resolve
from cadenza import Cadenza, leggi_registrazione
import genera_fcpxml, genera_premiere
from genera_fcpxml import scrivi_fcpxml
from genera_premiere import scrivi_edl, scrivi_xml_premiere
import tagli_da_atem

# La cadenza della registrazione: si legge da registrazione.json all'inizio di crea() (sezione 9.79).
TB = Cadenza()

# I file li legge il registratore stesso, con «mtsrec --sonda» (sezione 9.81): ffprobe.exe non è
# firmato e Smart App Control di Windows 11 lo bloccherebbe, quindi non viaggia più nel pacchetto.
# Nel pacchetto il registratore sta nella cartella sopra gli script; su questa macchina anche nella
# cartella di compilazione. ffprobe resta solo come ripiego per chi lancia gli script senza registratore.
REGISTRATORE = next((p for p in (Path(__file__).resolve().parent.parent / "mtsrec.exe",
                                 Path.home() / "WinISORecorder-build" / "mtsrec.exe") if p.exists()), None)
FFPROBE = next((str(p) for p in (Path(__file__).resolve().parent.parent / "ffprobe.exe", Path(r"C:\ffmpeg\bin\ffprobe.exe"))
                if p.exists()), "ffprobe")


def sonda_registratore(p):
    return json.loads(subprocess.run([str(REGISTRATORE), "--sonda", str(p)], capture_output=True, text=True,
                                     encoding="utf-8", errors="replace", check=True,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout)


def sonda(p):
    """Timecode di partenza, numero di fotogrammi e canali audio di un MOV, zero se è muto.

    Il numero dei fotogrammi si legge dall'indice del file (nb_frames), in un decimo di secondo.
    Contarli coi pacchetti (-count_packets) legge tutto il file: con dieci tracce da un'ora, 84 GB
    l'una, il progetto partiva dopo mezz'ora (15 novembre 2026). Si contano solo se l'indice non
    lo dice, come in un MOV a frammenti rimasto aperto. Lo fa il registratore, e solo senza registratore ffprobe."""
    if REGISTRATORE:
        r = sonda_registratore(p)
        return (tagli_da_atem.tc_da_testo(r["timecode"], TB), int(r["fotogrammi"]),
                int(r.get("canali", 2)) if r["audio"] else 0)

    def leggi(conta):
        voce = "nb_read_packets" if conta else "nb_frames"
        r = json.loads(subprocess.run(
            [FFPROBE, "-v", "error", *(["-count_packets"] if conta else []), "-of", "json",
             "-show_entries", f"stream=codec_type,channels,{voce}:stream_tags=timecode", str(p)],
            capture_output=True, text=True, check=True).stdout)["streams"]
        v = next(x for x in r if x["codec_type"] == "video")
        return r, int(v.get(voce) or 0)
    r, n = leggi(False)
    if n <= 0:
        r, n = leggi(True)
    tc = next(x["tags"]["timecode"] for x in r if x.get("tags", {}).get("timecode"))
    return tagli_da_atem.tc_da_testo(tc, TB), n, next((int(x.get("channels") or 2) for x in r if x["codec_type"] == "audio"), 0)


def cadenza_della_registrazione(cartella):
    """Da registrazione.json; se manca o è rovinato, da un MOV, che la porta con sé (sezione 9.107). Una
    registrazione interrotta non ha registrazione.json, e a 50 fps non va letta come se fosse a 25."""
    if leggi_registrazione(cartella) or not REGISTRATORE:
        return Cadenza.da_registrazione(cartella)
    for p in sorted(Path(cartella).glob("*.mov")):
        try:
            r = sonda_registratore(p)
            num, den = int(r["num"]), int(r["den"])
            return Cadenza(round(num / den), num, den, ";" in r["timecode"], bool(r.get("interlacciato")))
        except (OSError, ValueError, KeyError, ZeroDivisionError, subprocess.SubprocessError):
            continue
    return Cadenza.da_registrazione(cartella)


def leggi_file(cartella):
    """Le tracce della registrazione: timecode di partenza e numero di fotogrammi di ogni MOV."""
    camere = {}
    ordine_naturale = lambda x: [int(s) if s.isdigit() else s for s in re.split(r"(\d+)", x.name)]   # copia 2 prima di copia 10
    for p in sorted(Path(cartella).glob("*.mov"), key=ordine_naturale):
        n = len(camere) + 1
        try:
            tc, durata, canali = sonda(p)
            if durata <= 0:
                raise ValueError("no frames")
        except Exception as e:                 # un file rovinato toglie un angolo, non tutto il progetto (9.107)
            print(f"⚠ {p.name} skipped: {e}")
            AVVISI.append(f"{p.name} could not be read and is not in the project")
            continue
        # "audio" falso, fino alla beta 14, dava una timeline muta in Resolve: i file nel media pool l'audio ce
        # l'avevano, la multicamera e i tagli no (sezione 9.107). "audio_file" serve all'XML e all'EDL per Premiere
        camere[n] = {"n": n, "nome": p.name, "percorso": p.resolve(), "inizio": 0,
                     "durata": durata, "tc": tc, "audio": canali > 0, "audio_file": canali > 0, "canali": canali, "angolo": f"angolo-{n}"}
    return camere


def arrivi_registratore(cartella):
    """Gli arrivi dei fotogrammi dal CSV della prima traccia che ha il timecode dal segnale. Solo i CSV che
    hanno il loro MOV: nella cartella ci sono anche marker.csv e tagli.csv, e marker.csv preso per una traccia
    fermava tutto il montaggio quando i nomi delle tracce venivano dopo «marker» (sezione 9.107)."""
    csv = [p for p in sorted(m.with_suffix(".csv") for m in Path(cartella).glob("*.mov")) if p.exists()]
    for orologio_computer in (False, True):          # nessuna traccia col timecode dal segnale: vale l'ora dei file (9.108)
        for p in csv:
            arrivi = tagli_da_atem.arrivi_da_csv(p, TB, orologio_computer)
            if arrivi:
                return arrivi
    return None


def porte_dei_file(cartella):
    """Quale porta ha registrato ogni file, da registrazione.json. Dalla pagina del registratore i file
    prendono il nome della sorgente dell'ATEM, «Camera 1», e non più quello della porta (sezione 10).
    Le registrazioni di prima non lo hanno: lì la porta si ricava dal nome del file."""
    return {t["file"]: t["porta"] for t in leggi_registrazione(cartella).get("tracce", [])
            if isinstance(t, dict) and "file" in t and "porta" in t}


def sorgenti_da_mappa(cartella, camere):
    """Quale ingresso dell'ATEM registra ogni traccia, senza dirlo a mano (sezione 9.58).

    porte.json, copiata dal registratore alla partenza, dice su quale aux è cablata ogni porta;
    atem.jsonl ha la sorgente di ogni aux nello stato che l'ATEM manda all'aggancio. Restituisce
    {ingresso: traccia}, la traccia che registra il programma del M/E 1 oppure None, e le righe da stampare.
    """
    mappa, registro = cartella / "porte.json", cartella / "atem.jsonl"
    if not mappa.exists() or not registro.exists():
        return {}, None, []
    try:
        porte = json.loads(mappa.read_text(encoding="utf-8"))["porte"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"⚠ porte.json not readable: {e}")
        AVVISI.append("the input map of this recording could not be read, so the cuts may be on the wrong angle")
        return {}, None, []
    aux, cambiate, pronto = {}, set(), False
    for e in tagli_da_atem.righe_registro(registro):
        if e.get("cmd") == "AuxS":
            b = bytes.fromhex(e["hex"])
            n, s = b[0] + 1, int.from_bytes(b[2:4], "big")
            if not pronto:
                aux[n] = s
            elif aux.get(n) != s:
                cambiate.add(n)
        elif e.get("cmd") == "InCm":
            pronto = True
    sorgenti, programma, righe = {}, None, []
    porta_di = porte_dei_file(cartella)
    for n, c in sorted(camere.items()):
        stem = Path(c["nome"]).stem
        porta = porta_di.get(stem, re.sub(r" copia \d+$", "", stem))
        if porta not in porte:
            righe.append(f"  {Path(c['nome']).stem}: ⚠ input not in the input map")
            continue
        a = porte[porta]["aux"]
        s = aux.get(a)
        if s is None:
            righe.append(f"  {Path(c['nome']).stem}: ⚠ AUX {a} is not in the ATEM log")
            continue
        if s == 10010 and programma is None:
            programma = n                                    # il programma del M/E 1: va sotto i tagli
        elif 0 < s < 1000:
            sorgenti.setdefault(s, n)
        if a in cambiate:
            AVVISI.append(f"AUX {a} was switched during the recording: check the angle of {Path(c['nome']).stem}")
        righe.append(f"  {Path(c['nome']).stem} ← AUX {a} ← source {s}"
                     + (f"  ⚠ AUX {a} changed during the recording" if a in cambiate else ""))
    return sorgenti, programma, righe


def clip_hyperdeck_abbinate(cartella):
    """Le clip HyperDeck che la pagina ha abbinato agli ingressi dell'ATEM (clip_hyperdeck.py, sezione 9.72):
    hyperdeck.json nella cartella della registrazione, {"cartella": …, "abbinamenti": "file=ingresso|…"},
    con l'ingresso numero dell'ATEM o «program». Le clip senza ingresso non entrano."""
    f = Path(cartella) / "hyperdeck.json"
    if not f.exists():
        return []
    try:
        j = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"⚠ hyperdeck.json not readable, HyperDeck clips left out: {e}")
        return []
    base = Path(j.get("cartella", ""))
    out = []
    for voce in filter(None, j.get("abbinamenti", "").split("|")):
        file, _, ingresso = voce.rpartition("=")
        if not file or not (ingresso == "program" or ingresso.isdigit()):
            continue
        p = base / file
        if p.exists():
            out.append((p, ingresso))
        else:
            print(f"⚠ HyperDeck clip not found: {p}")
    return out


def aggiungi_hyperdeck(camere, hd_ingressi, sorgenti, programma, nomi):
    """Le clip HyperDeck diventano le sorgenti degli ingressi che nessuna traccia DeckLink registra: le tracce
    del registratore hanno la precedenza. Due clip sullo stesso ingresso: vince quella che copre di più la
    registrazione. Restituisce l'angolo del programma, che una clip «program» dà se non c'è già."""
    fine = durata_registrazione(camere)
    comune = lambda n: max(0, min(camere[n]["inizio"] + camere[n]["durata"], fine) - max(camere[n]["inizio"], 0))
    da_decklink = set(sorgenti)
    for n in sorted(hd_ingressi, key=comune, reverse=True):
        ing = hd_ingressi[n]
        if comune(n) == 0:
            print(f"⚠ {camere[n]['nome']}: does not overlap the recording, angle only")
        elif ing == "program":
            if programma is None:
                programma = n
                nomi[n] = f"{nomi[n]} - Program"
            else:
                print(f"⚠ {camere[n]['nome']}: there is already a program angle, angle only")
        elif int(ing) in da_decklink:
            print(f"⚠ {camere[n]['nome']}: ATEM input {ing} is already recorded by a DeckLink track, angle only")
        elif int(ing) in sorgenti:
            print(f"⚠ {camere[n]['nome']}: another HyperDeck clip covers ATEM input {ing} longer, angle only")
        else:
            sorgenti[int(ing)] = n
    return programma


def durata_registrazione(camere):
    """Quanto dura la registrazione: la traccia più lunga. Dopo un guasto una traccia può finire prima delle
    altre, e contando la più corta si perdevano i tagli di tutte da lì in poi (sezione 9.107)."""
    return max(c["inizio"] + c["durata"] for c in camere.values() if not c.get("esterna"))


def copri_buchi(tagli, camere, programma, fine):
    """Un pezzo della timeline su una clip HyperDeck che non lo copre tutto va sul programma, se c'è e lo
    copre, con una nota: una clip partita tardi o fermata prima non deve lasciare buchi neri. Vale anche per
    una traccia del registratore finita prima delle altre, oltre i pochi fotogrammi che ballano allo STOP."""
    margine = lambda n: 0 if camere[n].get("esterna") else round(2 * TB.fps)
    copre = lambda n, a, b: camere[n]["inizio"] <= a and b <= camere[n]["inizio"] + camere[n]["durata"] + margine(n)
    out = []
    for i, (fr, n, tipo, durata, nota) in enumerate(tagli):
        b = tagli[i + 1][0] if i + 1 < len(tagli) else fine
        if not copre(n, fr, b):
            if programma is not None and programma != n and copre(programma, fr, b):
                nota = "; ".join(x for x in (nota, f"{camere[n]['nome']} does not cover this part, program used here") if x)
                n = programma
            else:
                nota = "; ".join(x for x in (nota, f"{camere[n]['nome']} does not cover all of this part") if x)
        out.append((fr, n, tipo, durata, nota))
    return out


def tagli_veri(camere, cartella, sorgenti, programma):
    """I tagli del registro dell'ATEM, in fotogrammi dall'inizio della registrazione.

    sorgenti: {ingresso ATEM: numero della traccia}. programma: numero dell'angolo per gli
    ingressi senza traccia, oppure None. Restituisce anche la tabella da salvare in tagli.csv.
    """
    tracce = [c for c in camere.values() if c["inizio"] == 0 and not c.get("esterna")]
    inizio = min(c["tc"] for c in tracce)
    durata = durata_registrazione(camere)
    tagli, nomi, programma_a = tagli_da_atem.leggi(cartella / "atem.jsonl", TB, arrivi_registratore(cartella), inizio)
    nome = lambda s: nomi.get(s, (str(s), ""))[0]

    def angolo(s, lista):
        if s in sorgenti:
            return sorgenti[s], ""
        if programma is not None:
            return programma, f"{nome(s)}: no track records it, program used here"
        return (lista[-1][1] if lista else min(camere)), f"{nome(s)}: no track records it"

    lista, tabella = [], []
    a, nota = angolo(programma_a(inizio), lista)
    lista.append((0, a, "cut", 0, nota))
    tabella.append((tagli_da_atem.tc_testo(inizio, TB), "start", "", nome(programma_a(inizio)), camere[a]["nome"]))
    for t in tagli:
        if not 0 < t["fr"] < durata:
            continue
        lunga, avviso = t["durata"], ""
        if t["tipo"] == "mix" and t["fr"] + lunga > durata:          # lo STOP è arrivato a dissolvenza in corso
            lunga, avviso = durata - t["fr"], "the recording stopped during this dissolve"
        fr = t["fr"] + (lunga // 2 if t["tipo"] == "mix" else 0)     # la dissolvenza si dà dal centro
        if fr == lista[-1][0] and len(lista) > 1:                    # due cambi sullo stesso fotogramma: vale l'ultimo
            lista.pop()
            tabella.pop()
        fr = max(fr, lista[-1][0] + 1)                               # mai prima del pezzo che lo precede
        if fr >= durata:
            continue
        a, nota = angolo(t["sorgente"], lista)
        nota = "; ".join(x for x in (nota, t["nota"].strip(), avviso) if x)
        lista.append((fr, a, t["tipo"], lunga, nota))
        tabella.append((tagli_da_atem.tc_testo(t["tc"], TB), t["tipo"], t["durata"] or "", nome(t["sorgente"]),
                        camere[a]["nome"]))
    return lista, tabella, nomi


def leggi_marker(cartella, inizio, durata):
    """I marker dati durante la registrazione, da marker.csv: (fotogramma dall'inizio, colore, nome, nota, durata)."""
    f = cartella / "marker.csv"
    if not f.exists():
        return []
    giorno = TB.giorno
    out = []
    for riga in f.read_text(encoding="utf-8", errors="replace").splitlines()[1:]:
        if not riga.strip():
            continue
        # il timecode può essere fra virgolette, e col drop-frame contiene il punto e virgola: nei file
        # scritti prima della 0.9 beta 5 senza virgolette (sezione 9.80)
        m = re.match(r'^"?(\d+:\d+:\d+[:;.,]\d+)"?;(.*)$', riga)
        if not m:
            continue
        tc = m.group(1)
        colore, dur, fonte, testo = (m.group(2).split(";", 3) + [""] * 4)[:4]
        try:
            fr = (tagli_da_atem.tc_da_testo(tc, TB) - inizio) % giorno
        except ValueError:
            continue
        if fr >= durata:
            print(f"⚠ marker at {tc} outside the recording: skipped")
            continue
        out.append((fr, colore or "Blue", testo or f"Marker {len(out) + 1}", f"{fonte} {tc}", max(1, int(dur) if dur.isdigit() else 1)))
    return out


def scrivi_edl_marker(marker, inizio, uscita):
    """Gli stessi marker in un EDL che Resolve importa sulla timeline (Timeline › Import › Timeline Markers
    from EDL): servono anche senza il .drp, su un'altra macchina."""
    righe = ["TITLE: mtsrec markers", "FCM: DROP FRAME" if TB.drop else "FCM: NON-DROP FRAME", ""]
    for i, (fr, colore, nome, nota, dur) in enumerate(marker, 1):
        a = tagli_da_atem.tc_testo(inizio + fr, TB)
        b = tagli_da_atem.tc_testo(inizio + fr + 1, TB)
        righe += [f"{i:03d}  001      V     C        {a} {b} {a} {b}  ",
                  f" |C:ResolveColor{colore} |M:{nome} |D:{dur}", ""]
    uscita.write_text("\n".join(righe), encoding="utf-8")


def tagli_finti(camere, ogni_secondi):
    fine = min(c["durata"] for c in camere.values())
    passo, numeri = round(ogni_secondi * TB.fps), sorted(camere)
    return [(fr, numeri[i % len(numeri)], "mix" if i % 5 == 4 else "cut", 12 if i % 5 == 4 else 0, "")
            for i, fr in enumerate(range(0, fine - passo, passo))]


AVVISI = []           # cose da controllare: vanno anche nella riga della pagina, non solo in questa finestra
SCRITTI = []          # i file per il montaggio già scritti: se poi Resolve non va, l'esito lo dice


def avvisi_testo():
    """Le cose da controllare in coda alla riga dell'esito: le prime tre, il resto sta nella finestra."""
    if not AVVISI:
        return ""
    unici = list(dict.fromkeys(AVVISI))
    return ". ⚠ " + "; ".join(unici[:3]) + (f"; and {len(unici) - 3} more" if len(unici) > 3 else "")


def scrivi_esito(cartella, ok, testo, resolve=True):
    """progetto.json, che il registratore legge per la pagina. Una riga, testo senza virgolette doppie.
    resolve=False: solo i file per il montaggio, senza progetto Resolve (allo STOP con l'opzione spenta, 9.104):
    Review non deve dire «Built»."""
    testo = " ".join(str(testo).replace('"', "'").split())
    esito = {"ok": ok, "testo": testo}
    if not resolve:
        esito["resolve"] = False
    try:
        # prima un file a parte e poi lo scambio: il registratore non deve mai leggerlo a metà
        tmp = cartella / "progetto.json.tmp"
        tmp.write_text(json.dumps(esito, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(cartella / "progetto.json")
    except OSError as e:
        print("⚠ result not written:", e)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("cartella")
    modo = ap.add_mutually_exclusive_group(required=True)
    modo.add_argument("--atem", action="store_true")
    modo.add_argument("--tagli-finti", type=int)
    ap.add_argument("--sorgenti", default="")
    ap.add_argument("--hyperdeck-clip")
    ap.add_argument("--progetto")
    ap.add_argument("--drp")
    ap.add_argument("--senza-resolve", action="store_true", help="files for editing only (FCPXML, Premiere XML, EDL), no Resolve project")
    ap.add_argument("--dal-registratore", action="store_true", help="launched by the recorder at STOP")
    a = ap.parse_args()
    cartella = Path(a.cartella)
    (cartella / "progetto.json").unlink(missing_ok=True)
    try:
        testo = crea(a, cartella)
        scrivi_esito(cartella, True, testo, resolve=not a.senza_resolve)
        return
    except SystemExit as e:
        motivo = str(e.code) if e.code not in (None, 0) else "exited without giving a reason"
    except Exception as e:
        motivo = f"{type(e).__name__}: {e}"
    altri = f"; the folder still contains {' and '.join(SCRITTI)}" if SCRITTI else ""
    scrivi_esito(cartella, False, f"Resolve project not created: {motivo}{altri}")
    print(f"\n⚠ Resolve project not created: {motivo}{altri}")
    if a.dal_registratore:
        # Prima aspettava Invio per sempre: la finestra restava aperta e teneva occupata la cartella del
        # programma (17 novembre 2026, 9.75). Ora un minuto per leggere, Invio la chiude prima.
        import msvcrt, time
        print("\nThis window closes by itself in 60 seconds, or press Enter.", flush=True)
        fine = time.time() + 60
        while time.time() < fine:
            if msvcrt.kbhit() and msvcrt.getwch() in "\r\n":
                break
            time.sleep(0.2)
    sys.exit(1)


def crea(a, cartella):
    """Fa tutto e restituisce la riga per la pagina del registratore."""
    global TB
    TB = cadenza_della_registrazione(cartella)
    genera_fcpxml.imposta_cadenza(TB)
    genera_premiere.imposta_cadenza(TB)
    print(f"frame rate: {TB.nome()}{' drop-frame' if TB.drop else ''}")
    camere = leggi_file(cartella)
    if not camere:
        sys.exit("no MOV files in the folder")
    partenze = {c["tc"] for c in camere.values()}
    if len(partenze) > 1:
        print("⚠ the tracks do not start at the same timecode:", sorted(partenze))
    inizio = min(partenze)
    nomi = {n: Path(c["nome"]).stem for n, c in camere.items()}

    programma = hd = None          # hd: la clip dell'HyperDeck, che non è una traccia del registratore
    esterne = set()                # le clip che non sono tracce del registratore: la loro durata non conta
    hd_ingressi = {}               # clip HyperDeck abbinate dalla pagina: {angolo: ingresso ATEM o "program"}
    for p, ingresso in clip_hyperdeck_abbinate(cartella):
        try:
            tc, durata, canali = sonda(p)
        except Exception as e:
            print(f"⚠ HyperDeck clip {p.name} skipped: {e}")
            continue
        n = max(camere) + 1
        scarto = (tc - inizio) % TB.giorno
        if scarto > TB.giorno // 2:
            scarto -= TB.giorno
        camere[n] = {"n": n, "nome": p.name, "percorso": p.resolve(), "inizio": scarto, "durata": durata, "tc": tc,
                     "audio": canali > 0, "audio_file": canali > 0, "canali": canali, "angolo": f"angolo-{n}", "esterna": True}
        nomi[n] = f"HyperDeck {p.stem}"
        esterne.add(n)
        hd_ingressi[n] = ingresso
        print(f"HyperDeck: {p.name} → {'program' if ingresso == 'program' else 'ATEM input ' + ingresso},"
              f" from {tagli_da_atem.tc_testo(tc, TB)}, {durata} frames, {scarto:+d} frames relative to the tracks")
    if a.hyperdeck_clip:
        p = Path(a.hyperdeck_clip)
        tc, durata, canali = sonda(p)
        programma = hd = max(camere) + 1
        camere[programma] = {"n": programma, "nome": p.name, "percorso": p.resolve(), "inizio": tc - inizio,
                             "durata": durata, "tc": tc, "audio": canali > 0, "audio_file": canali > 0, "canali": canali,
                             "angolo": f"angolo-{programma}", "esterna": True}
        nomi[programma] = "HyperDeck Program"
        esterne.add(hd)
        print(f"HyperDeck: {p.name}, from {tagli_da_atem.tc_testo(tc, TB)}, {durata} frames,"
              f" {tc - inizio:+d} frames relative to the tracks")

    fine = durata_registrazione(camere)          # dove finisce la timeline: una clip HyperDeck può andare oltre
    if a.atem:
        sorgenti = {}
        for voce in filter(None, a.sorgenti.split(";")):
            ingresso, pezzo = voce.split("=", 1)
            trovate = [n for n, c in camere.items() if n not in esterne and pezzo.lower() in c["nome"].lower()]
            if len(trovate) != 1:
                sys.exit(f"--sorgenti {voce}: {len(trovate)} tracks match, exactly one is needed")
            sorgenti[int(ingresso)] = trovate[0]
        if not a.sorgenti:
            sorgenti, prog_mappa, righe = sorgenti_da_mappa(cartella, {n: c for n, c in camere.items() if n not in esterne})
            if righe:
                print("sources from the input map:", *righe, sep="\n")
                if programma is None and prog_mappa is not None:
                    programma = prog_mappa
                    nomi[programma] = f"{nomi[programma]} - Program"
            else:
                print("⚠ neither --sorgenti nor porte.json: all cuts go to the program angle, if there is one")
        programma = aggiungi_hyperdeck(camere, hd_ingressi, sorgenti, programma, nomi)
        # Senza i tagli il progetto nasce lo stesso, con la multicamera e una timeline intera (9.107): senza ATEM,
        # col registro perso o senza timecode. Fino alla beta 14 non nasceva niente, neanche i file per il montaggio.
        try:
            tagli, tabella, nomi_atem = tagli_veri(camere, cartella, sorgenti, programma)
        except (OSError, tagli_da_atem.SenzaTimecode) as e:
            motivo = str(e) if isinstance(e, tagli_da_atem.SenzaTimecode) else "there is no ATEM log in this recording"
            print(f"⚠ no cuts: {motivo}")
            AVVISI.append(f"no cuts: {motivo}")
            unico = programma if programma is not None and not camere[programma].get("esterna") else min(camere)
            tagli, nomi_atem = [(0, unico, "cut", 0, "")], {}
            tabella = [(tagli_da_atem.tc_testo(inizio, TB), "start", "", "", camere[unico]["nome"])]
        tagli = copri_buchi(tagli, camere, programma, fine)
        # tagli.csv dice il file che la timeline usa davvero, anche dove copri_buchi ha cambiato angolo
        tabella = [r[:4] + (camere[t[1]]["nome"],) for r, t in zip(tabella, tagli)]
        for ingresso, n in sorgenti.items():
            nomi[n] = f"{nomi[n]} - {nomi_atem.get(ingresso, (str(ingresso),))[0]}"
        with open(cartella / "tagli.csv", "w", encoding="utf-8", newline="") as f:
            f.write("timecode;type;duration;ATEM input;file\n")
            # le virgolette dove serve: il timecode drop-frame contiene il separatore (9.80), e può
            # contenerlo anche il nome di una sorgente (9.107)
            scrittore = csv.writer(f, delimiter=";", lineterminator="\n")
            for r in tabella:
                scrittore.writerow(r)
        titolo, file_xml = "Edit from ATEM cuts", "Edit - ATEM cuts.fcpxml"
    else:
        tagli = tagli_finti({n: c for n, c in camere.items() if n not in esterne}, a.tagli_finti)
        titolo, file_xml = "Edit FAKE CUTS", "Edit - FAKE CUTS.fcpxml"

    # Il formato della registrazione: 1080 o UHD (sezione 9.74), progressivo o interlacciato (9.79).
    # Senza registrazione.json, HD come prima.
    modo = str(leggi_registrazione(cartella).get("modo", ""))
    larghezza, altezza = (3840, 2160) if modo.startswith("2160") else (1920, 1080)
    interlacciato = "i" in modo[4:5]
    fcpxml = cartella / file_xml
    r = scrivi_fcpxml(camere, tagli, fcpxml, nome=titolo, multicamera="Multicam",
                      programma=programma if programma is not None else 0, nomi_angoli=nomi, tc_inizio=inizio,
                      larghezza=larghezza, altezza=altezza, interlacciato=interlacciato, fine=fine)
    print(f"FCPXML: {r['pezzi']} clips, {r['dissolvenze']} dissolves, {r['angoli']} angles,"
          f" {len(r['note'])} notes -> {fcpxml}")
    SCRITTI.append("the FCPXML")
    marker = leggi_marker(cartella, inizio, fine)
    if marker:
        scrivi_edl_marker(marker, inizio, cartella / "Marker.edl")
        print(f"markers: {len(marker)} from marker.csv, also in Marker.edl")

    # Per Premiere e gli altri programmi: Final Cut Pro 7 XML ed EDL, con gli stessi tagli (genera_premiere.py).
    base = Path(file_xml).stem
    xp = scrivi_xml_premiere(camere, tagli, cartella / f"{base} - Premiere.xml", titolo, inizio, marker,
                             larghezza=larghezza, altezza=altezza, interlacciato=interlacciato, fine=fine)
    ep = scrivi_edl(camere, tagli, cartella / f"{base}.edl", titolo, inizio, fine=fine)
    print(f"Premiere: XML with {xp['pezzi']} clips and {xp['dissolvenze']} dissolves"
          f"{', audio follows video' if xp.get('audio') else ', no audio'}, EDL with {ep['eventi']} events "
          f"(import the EDL into Premiere at {TB.nome()} fps{' drop-frame' if TB.drop else ''})")
    SCRITTI[:] = ["the FCPXML", "the Premiere XML and EDL"]
    if a.senza_resolve:
        return "FCPXML, XML and EDL ready; Resolve project not requested" + avvisi_testo()

    resolve = collega_resolve()
    nome = a.progetto or f"mtsrec - {cartella.name}"
    esito = crea_in_resolve(resolve, fcpxml.resolve(), nome, titolo, r["note"], marker, larghezza, altezza,
                            cadenza=TB, interlacciato=interlacciato)
    print(f"Resolve: project “{esito['progetto']}”, {esito['pezzi']} clips, {esito['dissolvenze']} dissolves,"
          f" {esito['marker']} markers")

    pm = resolve.GetProjectManager()
    p = pm.GetCurrentProject()
    tl = p.GetCurrentTimeline()
    print("timeline:", tl.GetName(), "| start", tl.GetStartTimecode(), "| frames",
          tl.GetEndFrame() - tl.GetStartFrame())
    for c in p.GetMediaPool().GetRootFolder().GetClipList():
        pr = c.GetClipProperty()
        print(f"  {pr.get('Clip Name')}: {pr.get('Video Codec')} | {pr.get('Format')} | TC {pr.get('Start TC')}"
              f" | {pr.get('Frames')} frames | {pr.get('Type')}")
    drp = Path(a.drp) if a.drp else cartella / f"{esito['progetto']}.drp"
    ok = pm.ExportProject(esito["progetto"], str(drp), False)
    print(".drp:", drp if ok else "EXPORT FAILED", f"{drp.stat().st_size / 1e6:.1f} MB" if ok else "")
    def quanti(n, uno, tanti):
        return f"{n} {uno if n == 1 else tanti}"
    return (f"Resolve project ready: “{esito['progetto']}”, {quanti(esito['pezzi'], 'clip', 'clips')}, "
            f"{quanti(esito['dissolvenze'], 'dissolve', 'dissolves')}"
            f"{', ' + quanti(esito['marker'], 'marker', 'markers') if esito['marker'] else ''}"
            f"{'' if ok else '; .drp not exported'}{avvisi_testo()}")


if __name__ == "__main__":
    main()
