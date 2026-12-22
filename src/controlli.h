// Controlli prima del REC (sezione 9.50, punti 0-3): sistema, spazio, disco e processore.
// Non cambiano niente sulla macchina: dicono cosa va e cosa no, a semaforo.
#pragma once
#include <atomic>
#include <string>
#include <vector>

#include "codificatore.h"

enum class Semaforo { verde = 0, giallo = 1, rosso = 2 };

// Una riga dei controlli, per chi la vuole mostrare in una pagina invece che nella console.
// azione: quello che la pagina può aprire con un tasto, «windows-update» o niente.
struct Voce { Semaforo esito; std::string testo; std::string azione = {}; };

// Byte al secondo che una traccia scrive su disco: video, audio nel MOV e Broadcast WAV.
double byte_al_secondo(const ParametriCodifica& pc);

// Quanti secondi di registrazione stanno ancora nel disco della cartella. Meno di zero se il disco non risponde.
double secondi_rimasti(const std::string& cartella, int tracce, const ParametriCodifica& pc);

// Sotto un minuto la registrazione si ferma da sola, così i file si chiudono bene, e sotto un minuto non parte
// (Andrea, 22 dicembre 2026, sezione 9.108). MTSREC_STOP_DISCO la cambia, in secondi: solo per le prove.
int soglia_disco();

// Quelli che non dipendono dalla cartella: piano energetico, Windows Update, riavvio in sospeso.
Semaforo controlli_sistema(std::vector<Voce>* voci = nullptr);

// Quelli istantanei, da fare prima di ogni registrazione: sistema e spazio libero.
Semaforo controlli_rapidi(const std::string& cartella, int tracce, const ParametriCodifica& pc,
                          std::vector<Voce>* voci = nullptr);

// Tutti, con le misure: il disco scrive per secondi_disco al ritmo richiesto più il 30%,
// il processore codifica le tracce insieme più in fretta che può.
Semaforo controlli_completi(const std::string& cartella, int tracce, const ParametriCodifica& pc, int secondi_disco);

// Fotogrammi al secondo che il processore codifica in tutto con tracce codifiche insieme.
// ampiezza: la grana dell'immagine di prova, ±livelli (sezione 9.54). smetti: se diventa vero si ferma subito.
double codifica_al_massimo(int tracce, const ParametriCodifica& pc, double secondi, int ampiezza,
                           const std::atomic<bool>* smetti = nullptr);

// Quanto scrive il disco della cartella al massimo, in byte al secondo: tracce file insieme,
// per qualche secondo e al più tetto_byte. 0 se nella cartella non si riesce a scrivere.
double disco_al_massimo(const std::string& cartella, int tracce, const ParametriCodifica& pc, double secondi,
                        long long tetto_byte);
