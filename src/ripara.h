// La riparazione dopo un'interruzione (sezione 9.57), il prototipo era script\ripara_interrotti.py.
//
// Quando la macchina si spegne il MOV a frammenti resta leggibile, ma l'ultimo fotogramma può essere
// scritto a metà e l'ultimo frammento può avere meno audio che video; il WAV, scritto senza frammenti,
// ha più audio e le lunghezze dell'intestazione segnaposto. Si tiene per MOV e WAV la parte in cui
// video e audio sono interi tutti e due, senza ricodificare niente: i pacchetti si copiano, il PCM si
// taglia al campione. Gli originali non si cancellano, vanno in «interrotti», e ci vanno solo quando la copia
// riparata è finita e verificata: fino alla beta 14 ci andavano prima, e una riparazione interrotta a metà
// lasciava al loro posto un file illeggibile (sezione 9.107).
#pragma once
#include <functional>
#include <string>

// Il segno che una registrazione è cominciata e non è finita: lo scrive la partenza, lo toglie la fine.
inline const char* const FILE_IN_CORSO = "RECORDING IN PROGRESS.txt";
// Il nome di prima della traduzione in inglese (17 novembre 2026): una cartella interrotta allora si ripara lo stesso.
inline const char* const FILE_IN_CORSO_VECCHIO = "REGISTRAZIONE IN CORSO.txt";

// Vero quando bisogna smettere: si chiude il registratore, o parte un REC che ha la precedenza sul disco.
// Si guarda a ogni pacchetto, quindi si smette in pochi millesimi; gli originali restano al loro posto e la
// riparazione ricomincia da capo la volta dopo (sezione 9.107).
using Smetti = std::function<bool()>;

// Ripara tutti i MOV di una cartella, coi WAV accanto. La cadenza si legge da ogni MOV: fino alla beta 14 questa
// strada, quella di mtsrec --ripara, contava a 25 fotogrammi e dimezzava i MOV a 50. Restituisce quanti ne ha
// riparati, oppure uno di questi:
constexpr int RIPARA_FALLITA = -1;     // almeno un file resta com'era, e il segno resta nella cartella
constexpr int RIPARA_FERMATA = -2;     // l'ha chiesto smetti
constexpr int RIPARA_OCCUPATA = -3;    // un file è aperto in un altro programma: si riprova
int ripara_cartella(const std::string& cartella, const Smetti& smetti = {});

// All'apertura del registratore (18 novembre 2026): le registrazioni rimaste a metà nella cartella di
// destinazione, un livello sotto, si riparano da sole. Prima si riparavano solo registrando di nuovo nella
// stessa cartella, cosa che dalla pagina non succede mai perché ogni REC ha un nome nuovo: manuale e guida
// promettevano la riparazione all'apertura, e la prova da capo l'ha trovata mancante. Una cartella con un MOV
// scritto negli ultimi 30 secondi potrebbe essere ancora in corso, e si riprova ogni 5 secondi per al più 90:
// chi riapre subito dopo una caduta la trova riparata lo stesso (prova T8, 18 novembre 2026). Lo stesso per un
// file aperto in un altro programma. Restituisce quante cartelle ha riparato; se smetti diventa vero torna subito.
int ripara_interrotte(const std::string& destinazione, const Smetti& smetti = {});
