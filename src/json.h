// Il poco di JSON che serve: scrivere testi per la pagina e rileggere file piatti come le impostazioni.
// Niente libreria: i file li scrive il registratore stesso, una chiave per riga.
#pragma once
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <string>

// "testo" con le virgolette, pronto da mettere in un JSON.
inline std::string json_testo(const std::string& s) {
    std::string r = "\"";
    for (unsigned char c : s) {
        if (c == '"' || c == '\\') { r += '\\'; r += static_cast<char>(c); }
        else if (c == '\n') r += "\\n";
        else if (c == '\r') r += "\\r";
        else if (c == '\t') r += "\\t";
        else if (c < 0x20) { char b[8]; std::snprintf(b, sizeof b, "\\u%04x", c); r += b; }
        else r += static_cast<char>(c);
    }
    return r + "\"";
}

inline std::string json_num(double v, int decimali = 0) {
    char b[48];
    std::snprintf(b, sizeof b, "%.*f", decimali, v);
    return b;
}

inline const char* json_si(bool v) { return v ? "true" : "false"; }

// Il valore di una chiave al primo livello di un JSON piatto: il testo senza virgolette, oppure
// il numero o true/false come sono scritti. Vuoto se la chiave non c'è.
inline std::string json_valore(const std::string& j, const std::string& chiave) {
    const std::string cerca = "\"" + chiave + "\"";
    size_t p = j.find(cerca);
    if (p == std::string::npos) return {};
    p = j.find(':', p + cerca.size());
    if (p == std::string::npos) return {};
    ++p;
    while (p < j.size() && (j[p] == ' ' || j[p] == '\n' || j[p] == '\r' || j[p] == '\t')) ++p;
    if (p >= j.size()) return {};
    std::string r;
    if (j[p] == '"') {
        for (++p; p < j.size() && j[p] != '"'; ++p) {
            if (j[p] == '\\' && p + 1 < j.size()) {
                ++p;
                if (j[p] == 'n') r += '\n';
                else if (j[p] == 't') r += '\t';
                else if (j[p] == 'r') r += '\r';
                else if (j[p] == 'u' && p + 4 < j.size()) {
                    r += static_cast<char>(std::strtol(j.substr(p + 1, 4).c_str(), nullptr, 16));
                    p += 4;
                } else r += j[p];
            } else r += j[p];
        }
        return r;
    }
    while (p < j.size() && j[p] != ',' && j[p] != '}' && j[p] != '\n' && j[p] != '\r') r += j[p++];
    while (!r.empty() && r.back() == ' ') r.pop_back();
    return r;
}

// Un file intero in una stringa; vuota se non c'è.
inline std::string leggi_file(const std::wstring& percorso) {
    std::string r;
    if (FILE* f = _wfopen(percorso.c_str(), L"rb")) {
        char b[65536];
        for (size_t n; (n = std::fread(b, 1, sizeof b, f)) > 0;) r.append(b, n);
        std::fclose(f);
    }
    return r;
}

// Prima in un file accanto e poi al posto di quello vecchio: se la corrente manca a metà resta il file di prima
// e non uno tronco (beta 15, sezione 9.107). Se il cambio non riesce, perché un altro programma tiene aperto
// il vecchio, si riscrive sopra come prima.
inline bool scrivi_file(const std::wstring& percorso, const std::string& testo) {
    auto scrivi = [&testo](const std::wstring& p) {
        FILE* f = _wfopen(p.c_str(), L"wb");
        if (!f) return false;
        const bool ok = std::fwrite(testo.data(), 1, testo.size(), f) == testo.size();
        return std::fclose(f) == 0 && ok;
    };
    const std::wstring accanto = percorso + L".tmp";
    std::error_code ec;
    if (scrivi(accanto)) {
        std::filesystem::rename(accanto, percorso, ec);
        if (!ec) return true;
    }
    std::error_code tolto;
    std::filesystem::remove(accanto, tolto);
    return scrivi(percorso);
}

// Vero se il testo è UTF-8 ben formato e senza zeri in mezzo. Quello che arriva dalla rete si guarda prima di
// usarlo come percorso: std::filesystem lancia un errore sui byte sbagliati, e una richiesta come
// /cartelle?percorso=%FF chiudeva il registratore anche mentre registrava (beta 15, sezione 9.107).
inline bool utf8_valido(const std::string& s) {
    for (size_t i = 0; i < s.size();) {
        const unsigned char c = static_cast<unsigned char>(s[i]);
        const size_t n = c < 0x80 ? 0 : c >= 0xC2 && c <= 0xDF ? 1 : (c & 0xF0) == 0xE0 ? 2 : c >= 0xF0 && c <= 0xF4 ? 3 : 9;
        if (c == 0 || n == 9 || i + n >= s.size() + (n == 0)) return false;
        for (size_t k = 1; k <= n; ++k)
            if ((static_cast<unsigned char>(s[i + k]) & 0xC0) != 0x80) return false;
        const unsigned char d = n ? static_cast<unsigned char>(s[i + 1]) : 0;
        if ((c == 0xE0 && d < 0xA0) || (c == 0xED && d > 0x9F) || (c == 0xF0 && d < 0x90) || (c == 0xF4 && d > 0x8F)) return false;
        i += n + 1;
    }
    return true;
}
