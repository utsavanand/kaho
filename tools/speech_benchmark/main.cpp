// Standalone offline inference harness: no microphone, keyboard, clipboard or sockets.
#include "whisper.h"
#include "json.hpp"
#include <windows.h>
#include <psapi.h>
#include <algorithm>
#include <chrono>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

using json = nlohmann::ordered_json;
using Clock = std::chrono::steady_clock;

static double seconds(Clock::time_point start) {
    return std::chrono::duration<double>(Clock::now() - start).count();
}

static double cpu_seconds() {
    FILETIME creation, exit, kernel, user;
    if (!GetProcessTimes(GetCurrentProcess(), &creation, &exit, &kernel, &user)) {
        throw std::runtime_error("Cannot measure process CPU time");
    }
    const uint64_t k = (uint64_t(kernel.dwHighDateTime) << 32) | kernel.dwLowDateTime;
    const uint64_t u = (uint64_t(user.dwHighDateTime) << 32) | user.dwLowDateTime;
    return double(k + u) / 10000000.0;
}

static uint32_t little(const std::vector<uint8_t> & data, size_t offset, size_t count) {
    if (offset > data.size() || count > data.size() - offset) {
        throw std::runtime_error("Truncated WAV header");
    }
    uint32_t value = 0;
    for (size_t n = 0; n < count; ++n) value |= uint32_t(data[offset + n]) << (8 * n);
    return value;
}

static bool tag(const std::vector<uint8_t> & data, size_t offset, const char * value) {
    return offset <= data.size() && data.size() - offset >= 4 &&
           std::equal(data.begin() + offset, data.begin() + offset + 4, value);
}

static std::vector<float> decode_wav(const std::vector<uint8_t> & data) {
    if (!tag(data, 0, "RIFF") || !tag(data, 8, "WAVE") ||
        little(data, 4, 4) != data.size() - 8) {
        throw std::runtime_error("Expected a complete RIFF/WAVE file");
    }
    bool format = false, found_audio = false;
    std::vector<float> audio;
    for (size_t offset = 12; offset < data.size();) {
        const uint32_t size = little(data, offset + 4, 4);
        const size_t start = offset + 8;
        if (start > data.size() || size > data.size() - start) {
            throw std::runtime_error("WAV chunk exceeds file size");
        }
        if (tag(data, offset, "fmt ")) {
            if (format || size < 16 || little(data, start, 2) != 1 ||
                little(data, start + 2, 2) != 1 || little(data, start + 4, 4) != 16000 ||
                little(data, start + 8, 4) != 32000 || little(data, start + 12, 2) != 2 ||
                little(data, start + 14, 2) != 16) {
                throw std::runtime_error("Only 16 kHz mono PCM16 is supported");
            }
            format = true;
        } else if (tag(data, offset, "data")) {
            if (found_audio || !size || size % 2 || size > 16000 * 2 * 120) {
                throw std::runtime_error("Invalid or oversized WAV audio");
            }
            found_audio = true;
            audio.reserve(size / 2);
            for (size_t n = start; n < start + size; n += 2) {
                audio.push_back(static_cast<int16_t>(little(data, n, 2)) / 32768.0f);
            }
        }
        const size_t next = start + size + (size & 1);
        if (next > data.size()) throw std::runtime_error("Missing WAV padding");
        offset = next;
    }
    if (!format || !found_audio) throw std::runtime_error("WAV format or audio missing");
    return audio;
}

static std::vector<float> read_wav(const std::filesystem::path & path) {
    const auto length = std::filesystem::file_size(path);
    if (length > 8 * 1024 * 1024) throw std::runtime_error("WAV file exceeds size limit");
    std::ifstream input(path, std::ios::binary);
    std::vector<uint8_t> bytes(static_cast<size_t>(length));
    if (!input.read(reinterpret_cast<char *>(bytes.data()), bytes.size())) {
        throw std::runtime_error("Cannot read WAV");
    }
    return decode_wav(bytes);
}

static void save(const std::filesystem::path & path, const json & report) {
    std::ofstream output(path, std::ios::binary | std::ios::trunc);
    output << report.dump(2) << '\n';
    output.flush();
    if (!output) throw std::runtime_error("Cannot write benchmark report");
}

int wmain(int argc, wchar_t ** argv) {
    if (argc != 6) {
        std::cerr << "Usage: speech-benchmark.exe MODEL CORPUS_JSON REPORT_JSON THREADS REPEATS\n";
        return 2;
    }
    const std::filesystem::path model_path(argv[1]), corpus_path(argv[2]), report_path(argv[3]);
    json report = {{"complete", false}, {"architecture", BENCH_ARCH},
                   {"engine_revision", WHISPER_REVISION}, {"measurements", json::array()}};
    try {
        const int threads = std::stoi(argv[4]), repeats = std::stoi(argv[5]);
        if (threads < 1 || threads > 32 || repeats < 1 || repeats > 10) {
            throw std::runtime_error("Threads must be 1-32 and repeats 1-10");
        }
        std::ifstream source(corpus_path);
        const auto corpus = json::parse(source);
        if (!corpus.is_array() || corpus.empty() || corpus.size() > 16) {
            throw std::runtime_error("Invalid corpus");
        }
        // Validate every input before allocating a model or starting inference.
        std::vector<std::vector<float>> samples;
        for (const auto & item : corpus) {
            const std::filesystem::path name(item.at("file").get<std::string>());
            if (name != name.filename() || name.extension() != ".wav") {
                throw std::runtime_error("Corpus WAV must be a plain filename");
            }
            samples.push_back(read_wav(corpus_path.parent_path() / name));
        }
        auto context_params = whisper_context_default_params();
        context_params.use_gpu = false;
        context_params.flash_attn = false;
        const auto load_start = Clock::now();
        // whisper.cpp's model API uses narrow paths. The PowerShell runner sets
        // a working directory and passes a relative ASCII model filename.
        std::unique_ptr<whisper_context, decltype(&whisper_free)> context(
            whisper_init_from_file_with_params(model_path.string().c_str(), context_params), whisper_free);
        if (!context) throw std::runtime_error("Speech model could not load");
        report["model_load_seconds"] = seconds(load_start);
        report["threads"] = threads;
        report["beam_size"] = 5;
        report["vad"] = false;
        report["precision"] = "GGML base model F16; not CTranslate2 int8";
        report["system_info"] = whisper_print_system_info();
        bool first_inference = true;
        for (size_t item_index = 0; item_index < corpus.size(); ++item_index) {
            const auto & audio = samples[item_index];
            for (const std::string language : {"en", "auto"}) {
                for (int run = 0; run <= repeats; ++run) {
                    auto params = whisper_full_default_params(WHISPER_SAMPLING_BEAM_SEARCH);
                    params.n_threads = threads;
                    params.beam_search.beam_size = 5;
                    params.greedy.best_of = 5;
                    params.language = language.c_str();
                    params.no_context = true;
                    params.print_progress = false;
                    params.print_realtime = false;
                    params.print_timestamps = false;
                    params.print_special = false;
                    const double cpu_start = cpu_seconds();
                    const auto start = Clock::now();
                    if (whisper_full(context.get(), params, audio.data(), static_cast<int>(audio.size()))) {
                        throw std::runtime_error("Transcription failed");
                    }
                    const double wall = seconds(start), cpu = cpu_seconds() - cpu_start;
                    std::string text;
                    for (int n = 0; n < whisper_full_n_segments(context.get()); ++n) {
                        text += whisper_full_get_segment_text(context.get(), n);
                    }
                    PROCESS_MEMORY_COUNTERS_EX memory{};
                    memory.cb = sizeof(memory);
                    if (!GetProcessMemoryInfo(GetCurrentProcess(),
                                             reinterpret_cast<PROCESS_MEMORY_COUNTERS *>(&memory),
                                             sizeof(memory))) {
                        throw std::runtime_error("Cannot measure process memory");
                    }
                    report["measurements"].push_back({
                        {"case", corpus[item_index].at("id")}, {"language", language},
                        {"run", run}, {"warm", run > 0}, {"first_inference", first_inference},
                        {"audio_seconds", audio.size() / 16000.0},
                        {"seconds", wall}, {"cpu_seconds", cpu},
                        {"working_set_bytes", memory.WorkingSetSize},
                        {"peak_working_set_bytes", memory.PeakWorkingSetSize},
                        {"text", text},
                    });
                    first_inference = false;
                    save(report_path, report);
                    std::cout << corpus[item_index].at("id") << " " << language
                              << " run " << run << ": " << wall << "s\n" << std::flush;
                }
            }
        }
        report["complete"] = true;
        save(report_path, report);
        return 0;
    } catch (const std::exception &) {
        // The input corpus is synthetic, but paths and exception details need
        // not become part of a shareable diagnostic report.
        report["error"] = "Benchmark failed; check the local engine log and input files.";
        try { save(report_path, report); } catch (...) {}
        std::cerr << "Benchmark failed.\n";
        return 1;
    }
}
