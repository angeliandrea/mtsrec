// Una registrazione, da REC a STOP. La usano la riga di comando e la pagina.
//
// Gli ingressi sono già aperti e girano: qui si attaccano le tracce, si avviano il registro
// dell'ATEM e l'HyperDeck, si fissa la partenza comune, e alla fine la fine comune, il rapporto
// e quello che serve al progetto Resolve. Le porte restano aperte: la pagina continua a guardarle.
#pragma once
#include <atomic>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "codificatore.h"
#include "esterni.h"
#include "traccia.h"

class Ingresso;
class Marcatore;

class Registrazione {
public:
    struct Parametri {
        std::string cartella;              // la cartella della registrazione: si crea, e non deve avere MOV
        ParametriCodifica pc;
        std::string modo = "1080p25";
        int copie = 1;                     // tracce per ingresso, per le prove di carico
        std::string atem, hyperdeck;
        std::vector<std::string> nomi;     // il nome del file di ogni ingresso; vuoto = il nome della porta
        bool forza = false;                // registra anche col semaforo rosso dei controlli
    };

    // I parametri si danno qui e non alla partenza: cartella e indirizzi la pagina li legge subito, da un altro filo.
    Registrazione(std::vector<Ingresso*> ingressi, Orologio& orologio, Marcatore* marcatore, Parametri p);
    ~Registrazione();

    // Parte: dura un secondo e mezzo, il tempo di sentire le porte. false con l'errore se non parte.
    // Un errore imprevisto a metà partenza smonta quello che era già partito, e si può riprovare.
    bool avvia(std::string& errore);
    // Fine comune, file chiusi, rapporto e registrazione.json scritti.
    void ferma();

    bool registra() const { return registra_; }
    const std::string& cartella() const { return p_.cartella; }
    int inizio() const { return inizio_; }
    int fine() const { return fine_; }
    int timecode() const;                  // il timecode dei file adesso
    int ancora_tc() const { return ancora_tc_; }             // il punto da cui contano i file: timecode e istante
    int64_t ancora_us() const { return ancora_us_; }
    int64_t persi() const;
    // Le tracce per /stato: nome del file, porta, fotogrammi scritti, riempiti, persi.
    std::string tracce_json() const;
    // Le righe dei controlli prima del REC, per la pagina.
    std::string controlli_json() const;
    // Vero se la partenza si è fermata su un controllo rosso.
    bool fermata_dal_rosso() const { return rosso_; }
    std::string hyperdeck_risposta() const;
    // Vero se il disco sta finendo e la registrazione va fermata adesso. Si chiama una volta al secondo: vuole due
    // letture di fila sotto la soglia, e un disco che per un attimo non risponde non è un disco pieno (sezione 9.108).
    bool disco_agli_sgoccioli();
    // Il registro dei tagli per /stato: se gira e quante volte è stato rilanciato (sezione 9.107).
    std::string registro_atem_json() const;

private:
    bool avvia_(std::string& errore);
    void ferma_();
    void smonta();                         // tutto fermo e chiuso, anche dopo una partenza a metà
    void guardia();                        // rilancia il registro dei tagli se si ferma da solo
    void ferma_guardia();
    void blocca_sospensione(bool si);
    std::vector<Ingresso*> ingressi_;
    Orologio& orologio_;
    Marcatore* marcatore_;
    Parametri p_;
    int disco_poco_ = 0;                   // letture di fila sotto la soglia
    mutable std::mutex m_;                 // tracce_, porte_ e controlli_: la pagina li legge mentre REC li crea
    std::vector<std::unique_ptr<Traccia>> tracce_;
    std::vector<std::string> porte_;       // la porta di ogni traccia
    std::vector<int> ritardi_;             // il ritardo tolto al timecode di ogni traccia, in fotogrammi
    RegistroAtem registro_;
    std::string controlli_;
    std::string hd_inizio_;                // la risposta dell'HyperDeck, protetta da m_hd_
    mutable std::mutex m_hd_;
    std::thread hd_filo_;                  // l'HyperDeck risponde coi suoi tempi: il REC non lo aspetta
    std::thread guardia_;
    std::atomic<bool> basta_guardia_{false}, registro_vivo_{false};
    std::atomic<int> rilanci_{0};
    void* blocco_ = nullptr;               // la richiesta a Windows di non andare in sospensione
    std::atomic<bool> registra_{false}, rosso_{false};
    int inizio_ = -1, fine_ = -1;
    int ancora_tc_ = 0;                    // il punto da cui conta il timecode dei file, fissato alla partenza
    int64_t ancora_us_ = 0;
};
