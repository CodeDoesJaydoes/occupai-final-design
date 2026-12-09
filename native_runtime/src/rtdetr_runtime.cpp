// Native inference through Microsoft's ONNX Runtime C++ API (MIT licensed SDK).
#include <onnxruntime_cxx_api.h>
#include <algorithm>
#include <chrono>
#include <cstring>
#include <memory>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <vector>

namespace {
Ort::Env env(ORT_LOGGING_LEVEL_WARNING, "OccupAI");
thread_local std::string last_error;
struct Runtime {
    std::unique_ptr<Ort::Session> session;
    std::string input, output;
    std::vector<int64_t> shape;
};
}

extern "C" {
const char* occupai_error() { return last_error.c_str(); }
const char* occupai_version() { return OrtGetApiBase()->GetVersionString(); }
void* occupai_create_with_units(const char* model, int use_coreml, const char* cache_dir,
                               const char* compute_units) {
    try {
        auto runtime = std::make_unique<Runtime>();
        Ort::SessionOptions options;
        options.SetIntraOpNumThreads(4);
        options.SetInterOpNumThreads(1);
        options.SetGraphOptimizationLevel(GraphOptimizationLevel::ORT_ENABLE_ALL);
        if (use_coreml) {
            const std::string units(compute_units ? compute_units : "ALL");
            if (units != "ALL" && units != "CPUAndGPU")
                throw std::runtime_error("Compute units must be ALL or CPUAndGPU");
            const auto providers = Ort::GetAvailableProviders();
            if (std::find(providers.begin(), providers.end(), "CoreMLExecutionProvider") == providers.end())
                throw std::runtime_error("This ONNX Runtime build has no CoreML provider");
            std::unordered_map<std::string, std::string> parameters = {
                {"ModelFormat", "MLProgram"}, {"MLComputeUnits", units},
                {"RequireStaticInputShapes", "1"}, {"ModelCacheDirectory", cache_dir}
            };
            options.AppendExecutionProvider("CoreML", parameters);
        }
        runtime->session = std::make_unique<Ort::Session>(env, model, options);
        Ort::AllocatorWithDefaultOptions allocator;
        runtime->input = runtime->session->GetInputNameAllocated(0, allocator).get();
        runtime->output = runtime->session->GetOutputNameAllocated(0, allocator).get();
        runtime->shape = runtime->session->GetInputTypeInfo(0).GetTensorTypeAndShapeInfo().GetShape();
        if (runtime->shape != std::vector<int64_t>({1, 3, 640, 640}))
            throw std::runtime_error("Expected static float32 NCHW 1x3x640x640 input");
        return runtime.release();
    } catch (const std::exception& error) { last_error = error.what(); return nullptr; }
}
// Keep the deployed ABI and its automatic selection unchanged.
void* occupai_create(const char* model, int use_coreml, const char* cache_dir) {
    return occupai_create_with_units(model, use_coreml, cache_dir, "ALL");
}
void occupai_destroy(void* handle) { delete static_cast<Runtime*>(handle); }
int occupai_infer(void* handle, float* input, int64_t input_count,
                  float* output, int64_t capacity, double* elapsed_ms) {
    try {
        if (!handle || input_count != 3 * 640 * 640) throw std::runtime_error("Invalid inference input");
        auto& r = *static_cast<Runtime*>(handle);
        auto memory = Ort::MemoryInfo::CreateCpu(OrtArenaAllocator, OrtMemTypeDefault);
        auto tensor = Ort::Value::CreateTensor<float>(memory, input, input_count, r.shape.data(), r.shape.size());
        const char* inputs[] = {r.input.c_str()};
        const char* outputs[] = {r.output.c_str()};
        const auto start = std::chrono::steady_clock::now();
        auto values = r.session->Run(Ort::RunOptions{nullptr}, inputs, &tensor, 1, outputs, 1);
        *elapsed_ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - start).count();
        auto info = values[0].GetTensorTypeAndShapeInfo();
        auto shape = info.GetShape();
        auto count = info.GetElementCount();
        if (shape.size() != 3 || shape[0] != 1 || shape[2] != 6 || count > static_cast<size_t>(capacity))
            throw std::runtime_error("Expected top-k RT-DETR output [1, queries, 6]");
        std::memcpy(output, values[0].GetTensorData<float>(), count * sizeof(float));
        return static_cast<int>(count / 6);
    } catch (const std::exception& error) { last_error = error.what(); return -1; }
}
}
