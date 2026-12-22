#include <windows.h>

#include "ripara.h"

#include "formato.h"

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <filesystem>
#include <map>
#include <thread>
#include <vector>

extern "C" {
#include <libavformat/avformat.h>
#include <libavutil/dict.h>
#include <libavutil/log.h>
}

namespace fs = std::filesystem;

namespace {

std::string u8(const fs::path& p) {
    const std::u8string s = p.u8string();
    return std::string(s.begin(), s.end());
}

// Quello che serve sapere di un file: i pacchetti video e quanti campioni interi di audio.
struct Esame {
    bool aperto = false;
    std::vector<int> video;           // dimensione di ogni fotogramma
    int64_t campioni = 0;             // campioni audio interi
    int blocco = 0;                   // byte per campione, tutti i canali
    bool ha_audio = false;
    std::string tc;
    Cadenza cad;                      // letta dal file: quanto dura ogni fotogramma
    bool cad_letta = false;
};

// Quello che c'è in una cartella, senza eccezioni: un errore qui all'apertura chiudeva il registratore (9.107).
std::vector<fs::directory_entry> voci(const fs::path& d) {
    std::vector<fs::directory_entry> v;
    std::error_code ec;
    for (fs::directory_iterator i(d, ec), fine; !ec && i != fine; i.increment(ec)) v.push_back(*i);
    return v;
}

bool c_e(const fs::path& p) { std::error_code ec; return fs::exists(p, ec); }
uintmax_t peso(const fs::path& p) { std::error_code ec; const uintmax_t n = fs::file_size(p, ec); return ec ? 0 : n; }

// Vero se un altro programma tiene aperto il file: spostarlo non riuscirebbe.
bool occupato(const fs::path& p) {
    if (!c_e(p)) return false;
    const HANDLE h = CreateFileW(p.c_str(), GENERIC_READ | DELETE, 0, nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (h != INVALID_HANDLE_VALUE) { CloseHandle(h); return false; }
    return GetLastError() == ERROR_SHARING_VIOLATION || GetLastError() == ERROR_LOCK_VIOLATION;
}

Esame esamina(const fs::path& p, const Smetti& smetti) {
    Esame e;
    AVFormatContext* f = nullptr;
    if (avformat_open_input(&f, u8(p).c_str(), nullptr, nullptr) < 0) return e;
    if (avformat_find_stream_info(f, nullptr) < 0) { avformat_close_input(&f); return e; }
    e.aperto = true;
    const int v = av_find_best_stream(f, AVMEDIA_TYPE_VIDEO, -1, -1, nullptr, 0);
    const int a = av_find_best_stream(f, AVMEDIA_TYPE_AUDIO, -1, -1, nullptr, 0);
    if (v >= 0)
        if (const AVDictionaryEntry* t = av_dict_get(f->streams[v]->metadata, "timecode", nullptr, 0)) e.tc = t->value;
    if (e.tc.empty())
        if (const AVDictionaryEntry* t = av_dict_get(f->metadata, "timecode", nullptr, 0)) e.tc = t->value;
    if (a >= 0) {
        const AVCodecParameters* c = f->streams[a]->codecpar;
        e.ha_audio = true;
        e.blocco = c->ch_layout.nb_channels * std::max(c->bits_per_coded_sample, 8) / 8;
    }
    // Un pacchetto audio è troncato se ha meno byte di quelli che servono per la durata che dichiara:
    // non se è solo più corto degli altri (sezione 9.53, la terza trappola).
    std::vector<std::pair<int, int64_t>> audio;     // byte, campioni dichiarati
    std::map<int64_t, int> durate;                  // di ogni fotogramma, nella base dei tempi del file
    AVPacket* k = av_packet_alloc();
    while (!(smetti && smetti()) && av_read_frame(f, k) >= 0) {
        if (k->stream_index == v) {
            e.video.push_back(k->size);
            if (k->duration > 0) ++durate[k->duration];
        } else if (k->stream_index == a) {
            const int64_t dichiarati = k->duration > 0
                ? av_rescale_q(k->duration, f->streams[a]->time_base, AVRational{1, 48000})
                : k->size / std::max(e.blocco, 1);
            audio.emplace_back(k->size, dichiarati);
        }
        av_packet_unref(k);
    }
    av_packet_free(&k);
    if (v >= 0) {
        // La cadenza è la durata più comune dei fotogrammi: a 25p, a 50p e nell'interlacciato torna sempre.
        AVRational r = f->streams[v]->r_frame_rate;
        if (!durate.empty()) {
            const int64_t d = std::max_element(durate.begin(), durate.end(), [](auto& x, auto& y) { return x.second < y.second; })->first;
            const AVRational tb = f->streams[v]->time_base;
            av_reduce(&r.num, &r.den, tb.den, tb.num * d, 1000000);
        }
        if (r.num > 0 && r.den > 0) {
            e.cad.num = r.num;
            e.cad.den = r.den;
            e.cad.base = static_cast<int>((r.num + r.den - 1) / r.den);   // 30000/1001 → 30
            e.cad_letta = true;
        }
    }
    while (!audio.empty() && audio.back().first < audio.back().second * e.blocco) audio.pop_back();
    for (const auto& [byte, n] : audio) e.campioni += std::min<int64_t>(n, byte / std::max(e.blocco, 1));
    avformat_close_input(&f);
    return e;
}

// Il DNxHD ha fotogrammi tutti della stessa dimensione: in fondo, uno più corto è scritto a metà.
int fotogrammi_interi(const std::vector<int>& dim) {
    if (dim.empty()) return 0;
    std::map<int, int> conta;
    for (int d : dim) ++conta[d];
    const int normale = std::max_element(conta.begin(), conta.end(),
                                         [](auto& x, auto& y) { return x.second < y.second; })->first;
    int n = static_cast<int>(dim.size());
    while (n > 0 && dim[n - 1] < normale) --n;
    return n;
}

bool segnaposto(const fs::path& wav) {
    unsigned char b[8] = {};
    FILE* f = _wfopen(wav.c_str(), L"rb");
    if (!f) return false;
    const size_t n = std::fread(b, 1, 8, f);
    std::fclose(f);
    return n == 8 && b[4] == 0xFF && b[5] == 0xFF && b[6] == 0xFF && b[7] == 0xFF;
}

// Un MOV rimasto a frammenti: la registrazione è stata interrotta prima che hybrid_fragmented lo
// riscrivesse come normale. Si guardano solo i blocchi di primo livello, saltando da uno all'altro.
// Premiere Pro non collega i MOV a frammenti (prova di Andrea del 7 novembre) e Resolve non ne
// decodifica l'audio PCM: anche un file intero va riscritto.
bool frammentato(const fs::path& mov) {
    FILE* f = _wfopen(mov.c_str(), L"rb");
    if (!f) return false;
    bool si = false;
    int64_t pos = 0;
    for (int giri = 0; giri < 100000; ++giri) {
        unsigned char h[16];
        if (_fseeki64(f, pos, SEEK_SET) != 0 || std::fread(h, 1, 8, f) != 8) break;
        uint64_t n = (uint64_t(h[0]) << 24) | (uint64_t(h[1]) << 16) | (uint64_t(h[2]) << 8) | h[3];
        if (n == 1) {
            if (std::fread(h + 8, 1, 8, f) != 8) break;
            n = 0;
            for (int i = 8; i < 16; ++i) n = (n << 8) | h[i];
        }
        if (h[4] == 'm' && h[5] == 'o' && h[6] == 'o' && h[7] == 'f') { si = true; break; }
        if (n < 8) break;                                  // 0 = fino in fondo, oppure blocco rotto
        pos += static_cast<int64_t>(n);
    }
    std::fclose(f);
    return si;
}

// Il file accanto, dove si scrive la copia riparata finché non è finita e verificata.
fs::path accanto(const fs::path& f) { return fs::path(f.wstring() + L".part"); }

// Il segno di una registrazione, o di una riparazione, non finita.
bool in_corso(const fs::path& d) { return c_e(d / FILE_IN_CORSO) || c_e(d / FILE_IN_CORSO_VECCHIO); }

// I MOV della cartella. Finché c'è il segno anche quelli che stanno solo in «interrotti», perché una riparazione si
// è fermata dopo aver spostato l'originale: senza, la traccia spariva e il segno veniva tolto lo stesso (sezione 9.107).
std::vector<fs::path> mov_di(const fs::path& d) {
    std::vector<fs::path> mov;
    std::error_code ec;
    for (const auto& e : voci(d))
        if (e.is_regular_file(ec) && e.path().extension() == ".mov") mov.push_back(e.path());
    if (in_corso(d))
        for (const auto& e : voci(d / "interrotti"))
            if (e.is_regular_file(ec) && e.path().extension() == ".mov" && !c_e(d / e.path().filename()) && !c_e(accanto(d / e.path().filename())))
                mov.push_back(d / e.path().filename());
    std::sort(mov.begin(), mov.end());
    return mov;
}

bool da_parte(const fs::path& f, fs::path& dest) {
    std::error_code ec;
    const fs::path cartella = f.parent_path() / "interrotti";
    fs::create_directories(cartella, ec);
    dest = cartella / f.filename();
    for (int i = 2; c_e(dest); ++i)
        dest = cartella / (f.stem().wstring() + L" (" + std::to_wstring(i) + L")" + f.extension().wstring());
    fs::rename(f, dest, ec);
    return !ec;
}

// Le copie rimaste da una riparazione interrotta. Se l'originale è già andato in «interrotti» la copia era
// verificata, e prende il suo posto; se è ancora lì la copia può essere a metà, e si rifà.
void riprendi_copie(const fs::path& d) {
    std::error_code ec;
    for (const auto& e : voci(d)) {
        if (e.path().extension() != ".part") continue;
        const fs::path finale = fs::path(e.path()).replace_extension();
        if (c_e(finale)) fs::remove(e.path(), ec);
        else fs::rename(e.path(), finale, ec);
    }
}

// Copia i primi «fotogrammi» fotogrammi video e i primi «campioni» campioni audio, tagliando il PCM
// al campione. Per il WAV fotogrammi è 0 e conta solo l'audio. Il timecode e il bext passano tali e quali.
bool copia(const fs::path& da, const fs::path& a, const char* formato, int fotogrammi, int64_t campioni,
           const Smetti& smetti, std::string& errore) {
    AVFormatContext* in = nullptr;
    AVFormatContext* out = nullptr;
    if (avformat_open_input(&in, u8(da).c_str(), nullptr, nullptr) < 0 || avformat_find_stream_info(in, nullptr) < 0) {
        errore = "cannot open " + u8(da);
        avformat_close_input(&in);
        return false;
    }
    avformat_alloc_output_context2(&out, nullptr, formato, u8(a).c_str());
    std::vector<int> mappa(in->nb_streams, -1);
    std::vector<int> blocco(in->nb_streams, 0);
    for (unsigned i = 0; i < in->nb_streams; ++i) {
        const AVStream* s = in->streams[i];
        const AVMediaType t = s->codecpar->codec_type;
        if (t != AVMEDIA_TYPE_VIDEO && t != AVMEDIA_TYPE_AUDIO) continue;   // la traccia timecode la rifà il muxer
        AVStream* o = avformat_new_stream(out, nullptr);
        avcodec_parameters_copy(o->codecpar, s->codecpar);
        o->codecpar->codec_tag = 0;
        o->time_base = s->time_base;
        o->avg_frame_rate = s->avg_frame_rate;
        av_dict_copy(&o->metadata, s->metadata, 0);
        mappa[i] = o->index;
        if (t == AVMEDIA_TYPE_AUDIO)
            blocco[i] = s->codecpar->ch_layout.nb_channels * std::max(s->codecpar->bits_per_coded_sample, 8) / 8;
    }
    av_dict_copy(&out->metadata, in->metadata, 0);
    AVDictionary* opz = nullptr;
    if (std::string(formato) == "wav") {
        av_dict_set(&opz, "write_bext", "1", 0);
        av_dict_set(&opz, "rf64", "auto", 0);
    }
    bool ok = avio_open(&out->pb, u8(a).c_str(), AVIO_FLAG_WRITE) >= 0 && avformat_write_header(out, &opz) >= 0;
    av_dict_free(&opz);
    if (!ok) errore = "cannot write " + u8(a);
    std::vector<int64_t> fatti(in->nb_streams, 0);
    AVPacket* k = av_packet_alloc();
    while (ok && av_read_frame(in, k) >= 0) {
        if (smetti && smetti()) { errore = "stopped"; ok = false; }
        const int i = k->stream_index;
        bool tieni = mappa[i] >= 0;
        if (tieni && blocco[i] == 0) {                       // video: i fotogrammi interi
            tieni = fatti[i] < fotogrammi;
            if (tieni) ++fatti[i];
        } else if (tieni) {                                   // audio: al campione esatto
            const int64_t qui = k->size / blocco[i];
            const int64_t resta = campioni - fatti[i];
            tieni = resta > 0;
            if (tieni && qui > resta) {
                k->size = static_cast<int>(resta * blocco[i]);
                k->duration = av_rescale_q(resta, AVRational{1, 48000}, in->streams[i]->time_base);
            }
            if (tieni) fatti[i] += std::min(qui, resta);
        }
        if (tieni) {
            av_packet_rescale_ts(k, in->streams[i]->time_base, out->streams[mappa[i]]->time_base);
            k->stream_index = mappa[i];
            k->pos = -1;
            if (av_interleaved_write_frame(out, k) < 0) { errore = "error writing " + u8(a); ok = false; }
        }
        av_packet_unref(k);
    }
    av_packet_free(&k);
    if (ok && av_write_trailer(out) < 0) { errore = "error closing " + u8(a); ok = false; }
    avio_closep(&out->pb);
    avformat_free_context(out);
    avformat_close_input(&in);
    return ok;
}

std::string time_reference(const fs::path& wav) {
    AVFormatContext* f = nullptr;
    std::string r;
    if (avformat_open_input(&f, u8(wav).c_str(), nullptr, nullptr) >= 0) {
        if (const AVDictionaryEntry* t = av_dict_get(f->metadata, "time_reference", nullptr, 0)) r = t->value;
        avformat_close_input(&f);
    }
    return r;
}

// Una traccia: il MOV e il WAV accanto. Restituisce 1 se ha riparato, 0 se era intera o non c'è niente da
// salvare, oppure uno dei valori RIPARA_*.
int ripara(const fs::path& mov, const Smetti& smetti) {
    const auto basta = [&smetti] { return smetti && smetti(); };
    const std::string nome = u8(mov.filename());
    const fs::path wav = fs::path(mov).replace_extension(".wav");
    if (occupato(mov) || occupato(wav)) {
        std::printf("%s: open in another program, not touched\n", nome.c_str());
        return RIPARA_OCCUPATA;
    }
    const fs::path originali = mov.parent_path() / "interrotti";
    fs::path da_mov = mov, da_wav = wav;
    Esame m = esamina(mov, smetti);
    if (basta()) return RIPARA_FERMATA;
    // Una riparazione della beta 14 o di prima, interrotta a metà: qui c'è una copia illeggibile, o niente, e
    // l'originale è già in «interrotti». Si riparte da lì.
    if (!m.aperto && c_e(originali / mov.filename())) {
        const Esame o = esamina(originali / mov.filename(), smetti);
        if (basta()) return RIPARA_FERMATA;
        if (o.aperto) { m = o; da_mov = originali / mov.filename(); }
    }
    if (!m.aperto) {
        // L'intestazione si scrive dopo il primo secondo: prima di quella nel file non c'è ancora niente.
        if (peso(mov) < 65536) { std::printf("%s: interrupted in its first second, nothing to repair\n", nome.c_str()); return 0; }
        std::printf("%s: unreadable, left as it is\n", nome.c_str());
        return RIPARA_FALLITA;
    }
    const bool wav_via = !c_e(wav) && in_corso(mov.parent_path()) && c_e(originali / wav.filename());
    const bool c_e_wav = c_e(wav) || wav_via;
    if (wav_via || (c_e_wav && segnaposto(wav) && c_e(originali / wav.filename()))) da_wav = originali / wav.filename();
    const Esame w = c_e_wav ? esamina(da_wav, smetti) : Esame{};
    if (basta()) return RIPARA_FERMATA;
    if (!m.cad_letta) { std::printf("%s: frame rate unreadable, left as it is\n", nome.c_str()); return RIPARA_FALLITA; }
    // A 29,97 i fotogrammi non hanno tutti gli stessi campioni: si contano come li ha scritti il codificatore.
    const Cadenza& cad = m.cad;
    auto campioni_di = [&cad](int64_t fotogrammi) { return fotogrammi * 48000LL * cad.den / cad.num; };
    auto fotogrammi_di = [&cad](int64_t campioni) { return campioni * cad.num / (48000LL * cad.den); };
    int tieni = fotogrammi_interi(m.video);
    if (m.ha_audio) tieni = std::min<int>(tieni, static_cast<int>(fotogrammi_di(m.campioni)));
    if (c_e_wav && w.aperto) tieni = std::min<int>(tieni, static_cast<int>(fotogrammi_di(w.campioni)));
    const bool a_frammenti = frammentato(da_mov);
    const bool fare_mov = da_mov != mov || a_frammenti || tieni < static_cast<int>(m.video.size()) ||
                          (m.ha_audio && m.campioni != campioni_di(tieni));
    const bool fare_wav = c_e_wav && w.aperto && (da_wav != wav || w.campioni != campioni_di(tieni) || segnaposto(wav));
    if (!fare_mov && !fare_wav) {
        std::printf("%s: intact, %zu frames\n", nome.c_str(), m.video.size());
        return 0;
    }
    if (tieni == 0) { std::printf("%s: no complete frame, nothing to repair\n", nome.c_str()); return 0; }
    // Le copie occupano quanto gli originali, che restano: se non ci stanno non si comincia.
    const uintmax_t serve = (fare_mov ? peso(da_mov) : 0) + (fare_wav ? peso(da_wav) : 0) + (200u << 20);
    std::error_code ec;
    const fs::space_info spazio = fs::space(mov.parent_path(), ec);
    if (!ec && spazio.available < serve) {
        std::printf("%s: not enough free space to repair it, %.1f GB needed and %.1f GB free: left as it is\n", nome.c_str(),
                    static_cast<double>(serve) / 1e9, static_cast<double>(spazio.available) / 1e9);
        return RIPARA_FALLITA;
    }
    const std::string tr_prima = c_e_wav ? time_reference(da_wav) : "";
    const fs::path mov_p = accanto(mov), wav_p = accanto(wav);
    auto butta = [&] { std::error_code e; fs::remove(mov_p, e); fs::remove(wav_p, e); };
    std::string errore;
    if ((fare_mov && !copia(da_mov, mov_p, "mov", tieni, campioni_di(tieni), smetti, errore)) ||
        (fare_wav && !copia(da_wav, wav_p, "wav", 0, campioni_di(tieni), smetti, errore))) {
        butta();
        if (basta()) return RIPARA_FERMATA;
        std::printf("%s: %s\n", nome.c_str(), errore.c_str());
        return RIPARA_FALLITA;
    }
    // Verifica prima di toccare gli originali: fotogrammi, campioni, timecode e bext come devono essere.
    std::string problemi;
    const Esame m2 = esamina(fare_mov ? mov_p : mov, smetti);
    if (static_cast<int>(m2.video.size()) != tieni || fotogrammi_interi(m2.video) != tieni)
        problemi += " MOV with " + std::to_string(m2.video.size()) + " frames;";
    if (m2.tc != m.tc) problemi += " MOV timecode " + m2.tc + " instead of " + m.tc + ";";
    if (m.ha_audio && m2.campioni != campioni_di(tieni)) problemi += " MOV audio " + std::to_string(m2.campioni) + ";";
    if (c_e_wav && w.aperto) {
        const fs::path& wv = fare_wav ? wav_p : wav;
        const Esame w2 = esamina(wv, smetti);
        if (w2.campioni != campioni_di(tieni)) problemi += " WAV with " + std::to_string(w2.campioni) + " samples;";
        if (time_reference(wv) != tr_prima) problemi += " time_reference lost;";
        if (segnaposto(wv)) problemi += " WAV header still a placeholder;";
    }
    if (basta()) { butta(); return RIPARA_FERMATA; }
    if (!problemi.empty()) {
        butta();
        std::printf("%s: ⚠ VERIFICATION FAILED:%s the original is left as it is\n", nome.c_str(), problemi.c_str());
        return RIPARA_FALLITA;
    }
    // Lo scambio: l'originale in «interrotti», la copia al suo posto.
    auto scambia = [&](bool fare, const fs::path& da, const fs::path& finale) {
        if (!fare) return true;
        std::error_code e;
        fs::path spostato;
        if (da == finale && !da_parte(finale, spostato)) return false;
        fs::rename(accanto(finale), finale, e);
        if (e && !spostato.empty()) { std::error_code indietro; fs::rename(spostato, finale, indietro); }
        return !e;
    };
    if (!scambia(fare_mov, da_mov, mov) || !scambia(fare_wav, da_wav, wav)) {
        butta();
        std::printf("%s: the repaired copy could not take the place of the original, left as it is\n", nome.c_str());
        return RIPARA_OCCUPATA;
    }
    if (fare_mov)
        std::printf("%s: MOV from %zu video frames and %lld audio frames to %d%s\n", nome.c_str(), m.video.size(),
                    static_cast<long long>(fotogrammi_di(m.campioni)), tieni, a_frammenti ? ", fragmented MOV rewritten as standard MOV" : "");
    if (fare_wav)
        std::printf("%s: WAV from %lld audio frames to %d, header rewritten\n", nome.c_str(),
                    static_cast<long long>(fotogrammi_di(w.campioni)), tieni);
    std::printf("%s: verified\n", nome.c_str());
    return 1;
}

}  // namespace

int ripara_cartella(const std::string& cartella, const Smetti& smetti) {
    const fs::path d = fs::u8path(cartella);
    riprendi_copie(d);
    const std::vector<fs::path> mov = mov_di(d);
    std::error_code ec;
    // ffmpeg protesta per ogni pacchetto troncato: è proprio quello che si sta riparando, e il resoconto lo diamo noi.
    const int livello = av_log_get_level();
    av_log_set_level(AV_LOG_FATAL);
    int riparati = 0, esito = 0;
    for (const auto& p : mov) {
        const int r = ripara(p, smetti);
        if (r > 0) ++riparati;
        if (r < 0 && esito != RIPARA_FALLITA) esito = r;
        if (r == RIPARA_FERMATA) { esito = r; break; }
    }
    av_log_set_level(livello);
    if (esito < 0) return esito;
    fs::remove(d / FILE_IN_CORSO, ec);
    fs::remove(d / FILE_IN_CORSO_VECCHIO, ec);
    return riparati;
}

// Una cartella interrotta: 1 riparata, 0 lasciata, -1 da riprovare fra poco perché un MOV è stato scritto negli
// ultimi 30 secondi o è aperto in un altro programma, RIPARA_FERMATA se bisogna smettere.
static int ripara_una(const fs::path& d, const Smetti& smetti) {
    std::error_code ec;
    if (!in_corso(d)) return 0;
    bool qualcuno = !mov_di(d).empty();
    const auto ora = fs::file_time_type::clock::now();
    for (const auto& e : voci(d)) {
        const std::string est = u8(e.path().extension());
        if (!e.is_regular_file(ec) || (est != ".mov" && est != ".part")) continue;
        qualcuno = true;
        const auto scritto = fs::last_write_time(e.path(), ec);
        if (est == ".mov" && !ec && ora - scritto < std::chrono::seconds(30)) return -1;
    }
    if (!qualcuno) return 0;
    const std::string nome = u8(d.filename());
    std::printf("interrupted recording \"%s\": repairing it\n", nome.c_str());
    const int n = ripara_cartella(u8(d), smetti);
    if (n == RIPARA_FERMATA) { std::printf("\"%s\": repair stopped, it starts again later\n", nome.c_str()); return n; }
    if (n == RIPARA_OCCUPATA) return -1;
    std::printf(n < 0 ? "⚠ \"%s\": repair not completed, the original files are still in place\n"
                      : "\"%s\": tracks repaired: %d, originals in the \"interrotti\" folder\n", nome.c_str(), n);
    return n >= 0 ? 1 : 0;
}

int ripara_interrotte(const std::string& destinazione, const Smetti& smetti) {
    std::error_code ec;
    const fs::path dest = fs::u8path(destinazione);
    if (destinazione.empty() || !fs::is_directory(dest, ec)) return 0;
    int fatte = 0;
    std::vector<fs::path> attese;
    for (const auto& d : voci(dest)) {
        if (!d.is_directory(ec)) continue;
        const int r = ripara_una(d.path(), smetti);
        if (r == RIPARA_FERMATA) return fatte;
        if (r > 0) ++fatte;
        if (r < 0) {
            std::printf("interrupted recording \"%s\": written less than 30 s ago or open in another program, repair in a moment\n",
                        u8(d.path().filename()).c_str());
            attese.push_back(d.path());
        }
    }
    // Riaperto subito dopo la caduta: i MOV sono «recenti» solo perché la caduta è di pochi secondi fa.
    // Si riprova ogni 5 secondi per al più 90, e si smette appena si chiude il registratore.
    const auto inizio = std::chrono::steady_clock::now();
    while (!attese.empty() && std::chrono::steady_clock::now() - inizio < std::chrono::seconds(90)) {
        for (int i = 0; i < 20; ++i) {
            if (smetti && smetti()) return fatte;
            std::this_thread::sleep_for(std::chrono::milliseconds(250));
        }
        std::vector<fs::path> ancora;
        for (const auto& d : attese) {
            const int r = ripara_una(d, smetti);
            if (r == RIPARA_FERMATA) return fatte;
            if (r > 0) ++fatte;
            if (r < 0) ancora.push_back(d);
        }
        attese.swap(ancora);
    }
    for (const auto& d : attese)
        std::printf("⚠ interrupted recording \"%s\": still in use, left as it is. It is repaired the next time the recorder opens\n",
                    u8(d.filename()).c_str());
    return fatte;
}
