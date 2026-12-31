#include "llama.h"

#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

namespace {

std::int64_t wall_ns() {
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
             std::chrono::system_clock::now().time_since_epoch()).count();
}

double wall_seconds() {
  return static_cast<double>(wall_ns()) / 1e9;
}

double steady_seconds() {
  return std::chrono::duration<double>(
      std::chrono::steady_clock::now().time_since_epoch()).count();
}

void wait_until_steady(double target) {
  const auto target_time = std::chrono::steady_clock::time_point(
      std::chrono::duration_cast<std::chrono::steady_clock::duration>(
          std::chrono::duration<double>(target)));
  std::this_thread::sleep_until(target_time);
}

struct StartTime {
  double wall_epoch = 0.0;
  double steady_epoch = 0.0;
  bool has_steady = false;
};

StartTime wait_for_start_file(const std::string& path) {
  for (;;) {
    std::ifstream input(path);
    double wall = 0.0, steady = 0.0;
    if (input >> wall) {
      const bool has_steady = static_cast<bool>(input >> steady);
      return {wall, steady, has_steady};
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
  }
}

std::string csv_escape(const std::string& value) {
  std::string out = "\"";
  for (char ch : value) {
    if (ch == '"') out += "\"\"";
    else if (ch == '\r' || ch == '\n') out += ' ';
    else out += ch;
  }
  out += '"';
  return out;
}

void batch_set_tokens(llama_batch_ext* batch, const llama_token* tokens,
                      int32_t count, llama_pos position) {
  llama_batch_ext_clear(batch);
  for (int32_t i = 0; i < count; ++i) {
    const int32_t index = llama_batch_ext_add_token(batch, 0, tokens[i]);
    const llama_pos pos = position + i;
    llama_batch_ext_set_pos(batch, index, &pos);
  }
  llama_batch_ext_set_output_logits(batch, count - 1, true);
}

std::string token_piece(const llama_vocab* vocab, llama_token id) {
  char buf[512];
  const int n = llama_token_to_piece(vocab, id, buf, sizeof(buf), 0, true);
  if (n <= 0) return {};
  return std::string(buf, n);
}

}  // namespace

int main(int argc, char** argv) {
  if (argc != 8 && argc != 9 && argc != 10) {
    std::fprintf(stderr,
                 "usage: %s MODEL START_FILE READY_FILE OUTPUT_CSV PROMPT N_PREDICT N_GL [WARMUP_TOKENS] [THREADS]\n",
                 argv[0]);
    return 2;
  }
  const std::string model_path = argv[1];
  const std::string start_path = argv[2];
  const std::string ready_path = argv[3];
  const std::string output_csv = argv[4];
  const std::string prompt = argv[5];
  const int n_predict = std::atoi(argv[6]);
  const int n_gpu_layers = std::atoi(argv[7]);
  const int warmup_tokens = argc >= 9 ? std::atoi(argv[8]) : 0;
  const int threads = argc >= 10 ? std::atoi(argv[9]) : 0;
  if (model_path.empty() || prompt.empty() || n_predict <= 0 || n_gpu_layers < 0 ||
      warmup_tokens < 0 || threads < 0) {
    std::fprintf(stderr, "ERROR: invalid model/prompt/n_predict/ngl\n");
    return 2;
  }

  llama_backend_init();
  llama_model_params model_params = llama_model_default_params();
  model_params.n_gpu_layers = n_gpu_layers;
  llama_model* model = llama_model_load_from_file(model_path.c_str(), model_params);
  if (model == nullptr) {
    std::fprintf(stderr, "ERROR: unable to load model %s\n", model_path.c_str());
    return 3;
  }
  const llama_vocab* vocab = llama_model_get_vocab(model);
  const int n_prompt = -llama_tokenize(vocab, prompt.c_str(), prompt.size(),
                                       nullptr, 0, true, true);
  if (n_prompt <= 0) {
    std::fprintf(stderr, "ERROR: prompt tokenization failed\n");
    llama_model_free(model);
    llama_backend_free();
    return 3;
  }
  std::vector<llama_token> prompt_tokens(static_cast<size_t>(n_prompt));
  if (llama_tokenize(vocab, prompt.c_str(), prompt.size(), prompt_tokens.data(),
                     prompt_tokens.size(), true, true) < 0) {
    std::fprintf(stderr, "ERROR: prompt tokenization copy failed\n");
    llama_model_free(model);
    llama_backend_free();
    return 3;
  }

  llama_context_params ctx_params = llama_context_default_params();
  ctx_params.n_ctx = static_cast<uint32_t>(n_prompt + n_predict + 8);
  ctx_params.n_batch = static_cast<uint32_t>(n_prompt);
  ctx_params.no_perf = false;
  if (threads > 0) {
    ctx_params.n_threads = threads;
    ctx_params.n_threads_batch = threads;
  }
  llama_context* ctx = llama_init_from_model(model, ctx_params);
  if (ctx == nullptr) {
    std::fprintf(stderr, "ERROR: unable to create llama_context\n");
    llama_model_free(model);
    llama_backend_free();
    return 4;
  }
  auto sampler_params = llama_sampler_chain_default_params();
  sampler_params.no_perf = false;
  llama_sampler* sampler = llama_sampler_chain_init(sampler_params);
  llama_sampler_chain_add(sampler, llama_sampler_init_greedy());
  llama_batch_ext* batch = llama_batch_ext_init(ctx);

  // Warm up the prefill and single-token decode graphs before the labelled
  // window, then clear the KV cache so the real prompt starts at position 0.
  if (warmup_tokens > 0) {
    batch_set_tokens(batch, prompt_tokens.data(), n_prompt, 0);
    if (llama_process(ctx, LLAMA_PROCESS_TYPE_DECODE, batch) != 0) {
      std::fprintf(stderr, "ERROR: warmup prefill failed\n");
      return 5;
    }
    llama_synchronize(ctx);
    llama_token warm = llama_sampler_sample(sampler, ctx, -1);
    for (int i = 1; i < warmup_tokens; ++i) {
      batch_set_tokens(batch, &warm, 1, n_prompt + i - 1);
      if (llama_process(ctx, LLAMA_PROCESS_TYPE_DECODE, batch) != 0) {
        std::fprintf(stderr, "ERROR: warmup decode failed at %d\n", i);
        return 5;
      }
      llama_synchronize(ctx);
      warm = llama_sampler_sample(sampler, ctx, -1);
    }
    llama_memory_clear(llama_get_memory(ctx), true);
    llama_synchronize(ctx);
    std::fprintf(stderr, "warmup_complete warmup_tokens=%d kv_cleared=1\n", warmup_tokens);
  }

  // The model/context/sampler are ready before signalling ready. The monitor
  // waits on the same future start file so its labelled window begins at the
  // first prefill, not at model loading/tokenization.
  {
    std::ofstream ready(ready_path);
    ready << "ready\n";
  }
  const StartTime start = wait_for_start_file(start_path);
  if (start.has_steady) {
    wait_until_steady(start.steady_epoch);
  } else {
    const double delay = start.wall_epoch - wall_seconds();
    if (delay > 0.0) std::this_thread::sleep_for(
        std::chrono::duration_cast<std::chrono::steady_clock::duration>(
            std::chrono::duration<double>(delay)));
  }

  std::ofstream log(output_csv);
  log << "window_index,phase,start_epoch_ns,end_epoch_ns,duration_ns,"
         "prompt_tokens,output_index,output_token_id,is_eog,output_piece\n";

  auto record_window = [&](int window_index, const char* phase,
                           std::int64_t begin_ns, std::int64_t end_ns,
                           int output_index, llama_token output_id, bool eog) {
    log << window_index << ',' << phase << ',' << begin_ns << ',' << end_ns << ','
        << (end_ns - begin_ns) << ',' << n_prompt << ',' << output_index << ','
        << static_cast<long long>(output_id) << ',' << (eog ? 1 : 0) << ','
        << csv_escape(token_piece(vocab, output_id)) << '\n';
    log.flush();
  };

  batch_set_tokens(batch, prompt_tokens.data(), n_prompt, 0);
  int n_pos = n_prompt;
  const std::int64_t prefill_begin = wall_ns();
  const int prefill_status = llama_process(ctx, LLAMA_PROCESS_TYPE_DECODE, batch);
  if (prefill_status != 0) {
    std::fprintf(stderr, "ERROR: prefill llama_process returned %d\n", prefill_status);
    return 5;
  }
  llama_synchronize(ctx);
  const std::int64_t prefill_end = wall_ns();
  llama_token next = llama_sampler_sample(sampler, ctx, -1);
  bool eog = llama_vocab_is_eog(vocab, next);
  record_window(0, "prefill", prefill_begin, prefill_end, 1, next, eog);
  int produced = 1;
  while (produced < n_predict && !eog) {
    batch_set_tokens(batch, &next, 1, n_pos);
    const std::int64_t begin_ns = wall_ns();
    const int status = llama_process(ctx, LLAMA_PROCESS_TYPE_DECODE, batch);
    if (status != 0) {
      std::fprintf(stderr, "ERROR: decode llama_process returned %d at output %d\n",
                   status, produced + 1);
      return 5;
    }
    llama_synchronize(ctx);
    const std::int64_t end_ns = wall_ns();
    ++n_pos;
    next = llama_sampler_sample(sampler, ctx, -1);
    eog = llama_vocab_is_eog(vocab, next);
    ++produced;
    record_window(produced - 1, "decode", begin_ns, end_ns, produced, next, eog);
  }

  std::fprintf(stderr,
               "status=complete prompt_tokens=%d output_tokens=%d phase_windows=%d "
               "ngl=%d model=%s\n",
               n_prompt, produced, produced, n_gpu_layers, model_path.c_str());
  llama_batch_ext_free(batch);
  llama_sampler_free(sampler);
  llama_free(ctx);
  llama_model_free(model);
  llama_backend_free();
  return 0;
}
