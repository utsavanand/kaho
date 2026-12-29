// Persistent, pipe-only local speech worker. Never writes audio or transcripts to disk.
#include "whisper.h"
#include "json.hpp"
#include <windows.h>
#include <fcntl.h>
#include <io.h>
#include <cmath>
#include <cstdio>
#include <cstdint>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

using json = nlohmann::ordered_json;

static void send(const json & value) {
    const auto line = value.dump() + "\n";
    if (line.size() > 1024 * 1024 || !std::cout.write(line.data(), line.size()).flush()) {
        throw std::runtime_error("Pipe write failed");
    }
}

static size_t read_model(void * file, void * data, size_t size) {
    return fread(data, 1, size, static_cast<FILE *>(file));
}
static bool model_eof(void * file) { return feof(static_cast<FILE *>(file)) != 0; }
static void close_model(void *) {} // File lifetime is owned by the caller.

int wmain(int argc, wchar_t ** argv) {
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
    if (argc == 2 && std::wstring(argv[1]) == L"--self-test") {
        send({{"ok", true}, {"architecture", BENCH_ARCH}, {"protocol", 1}});
        return 0;
    }
    if (argc != 4) return 2;
    try {
        const int threads = std::stoi(argv[2]);
        if (threads < 1 || threads > 32) return 2;
        const DWORD pid = std::stoul(argv[3]);
        HANDLE parent = OpenProcess(SYNCHRONIZE, FALSE, pid);
        if (!parent) return 2;
        std::thread([parent] {
            WaitForSingleObject(parent, INFINITE);
            CloseHandle(parent);
            ExitProcess(0);
        }).detach();
        whisper_log_set([](ggml_log_level, const char *, void *) {}, nullptr);
        std::unique_ptr<FILE, decltype(&fclose)> file(_wfopen(argv[1], L"rb"), fclose);
        if (!file) throw std::runtime_error("Model unavailable");
        whisper_model_loader loader{file.get(), read_model, model_eof, close_model};
        auto cp = whisper_context_default_params();
        cp.use_gpu = false;
        cp.flash_attn = false;
        std::unique_ptr<whisper_context, decltype(&whisper_free)> context(
            whisper_init_with_params(&loader, cp), whisper_free);
        file.reset();
        if (!context) throw std::runtime_error("Model load failed");
        send({{"ready", true}, {"protocol", 1}});
        while (true) {
            uint32_t length = 0;
            if (!std::cin.read(reinterpret_cast<char *>(&length), sizeof(length))) {
                return std::cin.eof() && std::cin.gcount() == 0 ? 0 : 1;
            }
            if (!length || length > 65536) throw std::runtime_error("Invalid header size");
            std::string header(length, '\0');
            if (!std::cin.read(header.data(), length)) throw std::runtime_error("Truncated header");
            const auto request = json::parse(header);
            const int count = request.at("samples").get<int>();
            const int beam = request.at("beam").get<int>();
            const auto language = request.at("language").get<std::string>();
            const auto prompt = request.at("prompt").get<std::string>();
            if (count < 1 || count > 16000 * 600 || beam < 1 || beam > 10 ||
                (language != "auto" && whisper_lang_id(language.c_str()) < 0)) {
                throw std::runtime_error("Invalid transcription request");
            }
            std::vector<float> audio(count);
            if (!std::cin.read(reinterpret_cast<char *>(audio.data()), count * sizeof(float))) {
                throw std::runtime_error("Truncated audio");
            }
            for (float sample : audio) {
                if (!std::isfinite(sample)) throw std::runtime_error("Nonfinite audio");
            }
            auto params = whisper_full_default_params(WHISPER_SAMPLING_BEAM_SEARCH);
            params.n_threads = threads;
            params.beam_search.beam_size = beam;
            params.greedy.best_of = 5;
            params.language = language.c_str();
            params.initial_prompt = prompt.empty() ? nullptr : prompt.c_str();
            params.no_context = !request.at("context").get<bool>();
            params.print_progress = false;
            params.print_realtime = false;
            params.print_timestamps = false;
            params.print_special = false;
            if (whisper_full(context.get(), params, audio.data(), count)) {
                throw std::runtime_error("Inference failed");
            }
            std::string text;
            for (int n = 0; n < whisper_full_n_segments(context.get()); ++n) {
                text += whisper_full_get_segment_text(context.get(), n);
            }
            send({{"text", text}});
        }
    } catch (...) {
        try { send({{"error", "Native speech failed"}}); } catch (...) {}
        return 1;
    }
}
