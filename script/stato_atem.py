"""Il formato video dell'ATEM per mtsrec: sola lettura in rete, UDP 9910 (sezione 9.79).

Si aggancia, aspetta lo stato iniziale (InCm) e stampa una riga JSON:
    {"ok": true, "video_mode": 10, "formato": "1080p25", "modello": "...", "media_pool_usati": 0}
«formato» è il nome del registratore (mtsrec\\src\\formato.cpp) o null se il registratore quel
formato non lo registra (720p, 8K, SD). Il registratore registra quello che dice l'ATEM, senza
convertire né scalare (Andrea, 17 novembre 2026).

Non manda niente che cambi lo stato dell'ATEM. Con --imposta cambia il formato: SOLO per le prove fuori
diretta, e cancella il media pool (manuale ATEM Constellation, pagina 31).

    py -3.13 stato_atem.py [--ip 192.168.10.240]
    py -3.13 stato_atem.py --ip 192.168.10.240 --imposta 1080p50
"""
import argparse, json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))   # il Python del pacchetto non guarda la cartella dello script
import sessione_atem

# Il numero del formato nel comando VidM (atem-connection, enum VideoMode) → nome del registratore.
# None: formati che l'ATEM ha e il registratore no.
VIDEO_MODE = {
    0: None, 1: None, 2: None, 3: None,                      # SD
    4: None, 5: None,                                        # 720p50, 720p59.94
    6: "1080i50", 7: "1080i59.94",
    8: "1080p23.98", 9: "1080p24", 10: "1080p25", 11: "1080p29.97", 12: "1080p50", 13: "1080p59.94",
    14: "2160p23.98", 15: "2160p24", 16: "2160p25", 17: "2160p29.97", 18: "2160p50", 19: "2160p59.94",
    20: None, 21: None, 22: None, 23: None, 24: None, 25: None,   # 8K
    26: "1080p30", 27: "1080p60", 28: None, 29: "1080i60",        # 28 = 720p60
}
NUMERO = {v: k for k, v in VIDEO_MODE.items() if v}


class Sessione(sessione_atem.Sessione):
    def __init__(self, ip, attesa=10.0):
        self.stato = {"video_mode": None, "modello": None, "media_pool_usati": 0, "media_pool": 0}
        super().__init__(ip, attesa)

    def _comando(self, nome, b):
        if nome == "VidM":
            self.stato["video_mode"] = b[0]
        elif nome == "_pin":
            self.stato["modello"] = b[:44].split(b"\0")[0].decode("utf-8", "replace")
        elif nome == "MPfe" and b[0] == 0:                 # un fotogramma fermo del media pool
            self.stato["media_pool"] += 1
            if b[4]:
                self.stato["media_pool_usati"] += 1
        elif nome == "MPfe" and b[0] != 0 and b[4]:        # fotogrammi delle clip
            self.stato["clip_usate"] = self.stato.get("clip_usate", 0) + 1
        elif nome == "MPCS" and len(b) > 1 and b[1]:         # una clip caricata
            self.stato["clip"] = self.stato.get("clip", 0) + 1

    def imposta(self, numero, attesa=8.0):
        return self.manda("CVdM", bytes([numero, 0, 0, 0]), lambda: self.stato["video_mode"] == numero, attesa, prove=1)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--ip", default="192.168.10.240")
    ap.add_argument("--imposta", help="test only, never during a live event: sets the ATEM video standard")
    a = ap.parse_args()
    try:
        s = Sessione(a.ip)
    except sessione_atem.NonRisponde as e:
        print(json.dumps({"ok": False, "errore": str(e)}, ensure_ascii=False))
        return 1
    try:
        if a.imposta:
            if a.imposta not in NUMERO:
                print(json.dumps({"ok": False, "errore": f"unknown format {a.imposta}"}))
                return 2
            if not s.imposta(NUMERO[a.imposta]):
                print(json.dumps({"ok": False, "errore": "the ATEM did not confirm the new standard",
                                  "video_mode": s.stato["video_mode"]}))
                return 1
        st = dict(s.stato)
        st["ok"] = True
        st["formato"] = VIDEO_MODE.get(st["video_mode"])
        print(json.dumps(st, ensure_ascii=False))
        return 0
    finally:
        s.chiudi()


if __name__ == "__main__":
    sys.exit(main())
