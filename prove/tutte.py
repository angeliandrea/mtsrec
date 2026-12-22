"""Lancia tutte le prove insieme, un gruppo per processo: un minuto invece di tre (beta 15, sezione 9.107).

    python tutte.py [cartella con mtsrec.exe]

Con la cartella del programma prova anche mtsrec.exe e gli script che gli stanno accanto, cioè quelli che
partono col pacchetto. Le prove che usano lo stesso indirizzo di ATEM finto stanno in un gruppo solo.
Esce con 1 se una prova non passa.
"""
import os, subprocess, sys, time
from pathlib import Path

QUI = Path(__file__).resolve().parent
GRUPPI = {"montaggio": ["prova_script.Tagli", "prova_script.Progetto"], "pacchetti": ["prova_script.Pacchetti"],
          "Review e rapporto": ["prova_script.Elenco", "prova_script.Rapporto"],
          "ATEM finto": ["prova_script.Rete", "prova_script.Registro"]}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ambiente = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    gruppi = dict(GRUPPI)
    if len(sys.argv) > 1:
        programma = Path(sys.argv[1]).resolve()
        ambiente.update(MTSREC_EXE=str(programma / "mtsrec.exe"), MTSREC_SCRIPT=str(programma / "script"))
        gruppi.update({"riparazione": ["prova_programma.Ripara", "prova_programma.Conti"], "avvio": ["prova_programma.Avvio"],
                       "diretta": ["prova_programma.Registra"], "partenza e disco pieno": ["prova_programma.Partenza", "prova_programma.DiscoPieno"]})
    t = time.time()
    processi = {n: subprocess.Popen([sys.executable, "-m", "unittest", *v], cwd=QUI, env=ambiente, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
                for n, v in gruppi.items()}
    male = 0
    for n, p in processi.items():
        testo = p.communicate()[0].strip()
        male += p.returncode != 0
        print(f"{'ok ' if p.returncode == 0 else 'NO '} {n}: {testo.splitlines()[-3] if p.returncode == 0 else ''}")
        if p.returncode:
            print(testo + "\n")
    print(f"{len(processi) - male} groups of {len(processi)} passed in {time.time() - t:.0f} s")
    return 1 if male else 0


if __name__ == "__main__":
    sys.exit(main())
