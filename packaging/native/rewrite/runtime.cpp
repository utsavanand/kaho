// Persistent native rewrite worker. Text travels only through inherited anonymous pipes.
#include "llama.h"
#include "nlohmann/json.hpp"
#include <windows.h>
#include <fcntl.h>
#include <io.h>
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

using json = nlohmann::ordered_json;
constexpr int context_size = 8192;
constexpr int batch_size = 512;
constexpr uint32_t max_request = 1024 * 1024;

static void send(const json & value) {
    const auto line = value.dump() + "\n";
    if (line.size() > max_request || !std::cout.write(line.data(), line.size()).flush()) {
        throw std::runtime_error("Pipe write failed");
    }
}

static std::vector<llama_token> tokenize(const llama_vocab * vocab, const std::string & text, bool special) {
    int size = -llama_tokenize(vocab, text.data(), static_cast<int>(text.size()), nullptr, 0, true, special);
    if (size < 0 || size > static_cast<int>(max_request)) throw std::runtime_error("Invalid token count");
    std::vector<llama_token> result(size);
    const int count = llama_tokenize(vocab, text.data(), static_cast<int>(text.size()),
                                     result.data(), size, true, special);
    if (count < 0) throw std::runtime_error("Tokenization failed");
    result.resize(count);
    return result;
}

static void decode(llama_context * ctx, std::vector<llama_token> & tokens, int start, int count) {
    auto batch = llama_batch_init(count, 0, 1);
    batch.n_tokens = count;
    for (int i = 0; i < count; ++i) {
        batch.token[i] = tokens[start + i];
        batch.pos[i] = start + i;
        batch.n_seq_id[i] = 1;
        batch.seq_id[i][0] = 0;
        batch.logits[i] = i == count - 1;
    }
    const int status = llama_decode(ctx, batch);
    llama_batch_free(batch);
    if (status) throw std::runtime_error("Decode failed");
}

static void generate(llama_context * ctx, const llama_vocab * vocab, const json & request,
                     std::vector<llama_token> & cached) {
    const auto prompt = request.at("prompt").get<std::string>();
    const int limit = request.at("max_tokens").get<int>();
    const bool probability = request.at("logprobs").get<bool>();
    if (limit < 1 || limit > 4096) throw std::runtime_error("Invalid generation limit");
    auto tokens = tokenize(vocab, prompt, true);
    if (tokens.empty() || tokens.size() >= context_size) throw std::runtime_error("Context exceeded");
    const int available = std::min(limit, context_size - static_cast<int>(tokens.size()));

    // Reuse only the matching prefix, always evaluating the last prompt token for fresh logits.
    size_t prefix = 0;
    while (prefix + 1 < tokens.size() && prefix < cached.size() && tokens[prefix] == cached[prefix]) ++prefix;
    if (!llama_memory_seq_rm(llama_get_memory(ctx), 0, static_cast<llama_pos>(prefix), -1)) {
        llama_memory_clear(llama_get_memory(ctx), true);
        prefix = 0;
    }
    for (int offset = static_cast<int>(prefix); offset < static_cast<int>(tokens.size()); offset += batch_size) {
        decode(ctx, tokens, offset, std::min(batch_size, static_cast<int>(tokens.size()) - offset));
    }
    cached = tokens;
    for (int n = 0; n < available; ++n) {
        const float * logits = llama_get_logits_ith(ctx, -1);
        if (!logits) throw std::runtime_error("Missing logits");
        const int vocabulary = llama_vocab_n_tokens(vocab);
        const llama_token token = static_cast<llama_token>(std::max_element(logits, logits + vocabulary) - logits);
        if (llama_vocab_is_eog(vocab, token)) {
            send({{"done", "stop"}});
            return;
        }
        std::string piece(256, '\0');
        int length = llama_token_to_piece(vocab, token, piece.data(), static_cast<int>(piece.size()), 0, true);
        if (length < 0) {
            piece.resize(-length);
            length = llama_token_to_piece(vocab, token, piece.data(), static_cast<int>(piece.size()), 0, true);
        }
        if (length < 0) throw std::runtime_error("Token decoding failed");
        piece.resize(length);
        // BPE tokens can split a UTF-8 character. The client decodes bytes incrementally.
        json response = {{"piece", std::vector<uint8_t>(piece.begin(), piece.end())}};
        if (probability) {
            double sum = 0;
            for (int i = 0; i < vocabulary; ++i) sum += std::exp(static_cast<double>(logits[i] - logits[token]));
            response["logprob"] = -std::log(sum);
        }
        send(response);
        if (n + 1 < available) {
            tokens.push_back(token);
            decode(ctx, tokens, static_cast<int>(tokens.size()) - 1, 1);
            cached.push_back(token);
        }
    }
    send({{"done", "length"}});
}

int wmain(int argc, wchar_t ** argv) {
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
    if (argc == 2 && std::wstring(argv[1]) == L"--self-test") {
        send({{"ok", true}, {"architecture", REWRITE_ARCH}, {"protocol", 1}});
        return 0;
    }
    if (argc != 4) return 2;
    try {
        const int threads = std::stoi(argv[2]);
        if (threads < 1 || threads > 32) return 2;
        HANDLE parent = OpenProcess(SYNCHRONIZE, FALSE, std::stoul(argv[3]));
        if (!parent) return 2;
        std::thread([parent] {
            WaitForSingleObject(parent, INFINITE);
            CloseHandle(parent);
            ExitProcess(0);
        }).detach();
        llama_log_set([](ggml_log_level, const char *, void *) {}, nullptr);
        llama_backend_init();
        std::unique_ptr<FILE, decltype(&fclose)> file(_wfopen(argv[1], L"rb"), fclose);
        if (!file) throw std::runtime_error("Model unavailable");
        auto mp = llama_model_default_params();
        mp.n_gpu_layers = 0;
        std::unique_ptr<llama_model, decltype(&llama_model_free)> model(
            llama_model_load_from_file_ptr(file.get(), mp), llama_model_free);
        if (!model) throw std::runtime_error("Model load failed");
        auto cp = llama_context_default_params();
        cp.n_ctx = context_size;
        cp.n_batch = cp.n_ubatch = batch_size;
        cp.n_threads = cp.n_threads_batch = threads;
        cp.flash_attn_type = LLAMA_FLASH_ATTN_TYPE_DISABLED;
        std::unique_ptr<llama_context, decltype(&llama_free)> ctx(llama_init_from_model(model.get(), cp), llama_free);
        if (!ctx) throw std::runtime_error("Context load failed");
        const auto * vocab = llama_model_get_vocab(model.get());
        std::vector<llama_token> cached;
        send({{"ready", true}, {"protocol", 1}});
        while (true) {
            uint32_t length = 0;
            if (!std::cin.read(reinterpret_cast<char *>(&length), sizeof(length))) {
                return std::cin.eof() && std::cin.gcount() == 0 ? 0 : 1;
            }
            if (!length || length > max_request) throw std::runtime_error("Invalid request size");
            std::string line(length, '\0');
            if (!std::cin.read(line.data(), length)) throw std::runtime_error("Truncated request");
            const auto request = json::parse(line);
            const auto operation = request.at("operation").get<std::string>();
            if (operation == "tokenize") {
                send({{"tokens", tokenize(vocab, request.at("text").get<std::string>(), false)}});
            } else if (operation == "generate") {
                generate(ctx.get(), vocab, request, cached);
            } else {
                throw std::runtime_error("Unknown operation");
            }
        }
    } catch (...) {
        try { send({{"error", "Native rewrite failed"}}); } catch (...) {}
        return 1;
    }
}
