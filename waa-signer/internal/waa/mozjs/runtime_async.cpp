// runtime_async.cpp 实现异常捕获、微任务队列、安全回调、XDR LRU 缓存、后台线程池、异步派发与运行时生命周期
#include "mozjs_internal.h"

#include <chrono>
#include <condition_variable>
#include <cstring>
#include <list>
#include <thread>
#include <utility>

#include "js/BuildId.h"
#include "js/CompilationAndEvaluation.h"
#include "js/ContextOptions.h"
#include "js/ErrorReport.h"
#include "js/Exception.h"
#include "js/GCAPI.h"
#include "js/HelperThreadAPI.h"
#include "js/Initialization.h"
#include "js/Interrupt.h"
#include "js/LocaleSensitive.h"
#include "js/MemoryFunctions.h"
#include "js/SavedFrameAPI.h"
#include "js/Warnings.h"
#include "js/WeakMap.h"
#include "js/experimental/JSStencil.h"
#include "js/friend/MicroTask.h"

// FrameLocation 读取 SavedFrame 栈中首个非 self-hosted 帧的来源、行号与 1 起始列号
void FrameLocation(JSContext* cx, JS::HandleObject stack, std::string* file, uint32_t* line, uint32_t* column) {
  if (!stack) {
    return;
  }
  JS::RootedString source(cx);
  if (JS::GetSavedFrameSource(cx, nullptr, stack, &source, JS::SavedFrameSelfHosted::Exclude) == JS::SavedFrameResult::Ok && source) {
    EncodeUTF8(cx, source, file);
  }
  JS::GetSavedFrameLine(cx, nullptr, stack, line, JS::SavedFrameSelfHosted::Exclude);
  JS::TaggedColumnNumberOneOrigin tagged;
  if (JS::GetSavedFrameColumn(cx, nullptr, stack, &tagged, JS::SavedFrameSelfHosted::Exclude) == JS::SavedFrameResult::Ok) {
    *column = tagged.oneOriginValue();
  }
}

// Capture 取出当前待决异常存入上下文，没有可捕获的异常时记为终止执行
void Capture(mz_context* mz) {
  JSContext* cx = mz->cx;
  CapturedException& captured = mz->exception;
  if (captured.value) {
    mz_release(mz, captured.value);
  }
  captured = CapturedException();
  captured.present = true;
  if (!JS_IsExceptionPending(cx)) {
    captured.message = mz->interrupt.load() ? "执行已中断" : "执行已终止";
    return;
  }
  JS::ExceptionStack exnStack(cx);
  if (!JS::StealPendingExceptionStack(cx, &exnStack)) {
    captured.message = "无法读取异常";
    JS_ClearPendingException(cx);
    return;
  }
  captured.value = Keep(mz, exnStack.exception());
  JS::ErrorReportBuilder report(cx);
  if (report.init(cx, exnStack, JS::ErrorReportBuilder::NoSideEffects)) {
    if (report.toStringResult()) {
      captured.message = report.toStringResult().c_str();
    }
    if (JSErrorReport* error = report.report()) {
      if (error->filename) {
        captured.filename = error->filename.c_str();
      }
      captured.line = error->lineno;
      captured.column = error->column.oneOriginValue();
    }
  }
  JS_ClearPendingException(cx);
  if (exnStack.stack()) {
    JS::RootedObject stack(cx, exnStack.stack());
    JS::RootedString text(cx);
    if (JS::BuildStackString(cx, nullptr, stack, &text) && text) {
      EncodeUTF8(cx, text, &captured.stack);
    }
    std::string file;
    uint32_t line = 0, column = 0;
    FrameLocation(cx, stack, &file, &line, &column);
    if (!file.empty() || line) {
      mz->throwFile = file;
      mz->throwLine = line;
      mz->throwColumn = column;
    }
  }
  JS_ClearPendingException(cx);
}

// ThrowNamed 以当前全局对象中名为 type 的构造器抛出异常（name 非空时作第二参数，如 DOMException）
// 找不到构造器时回退 JS_ReportErrorUTF8，始终返回 false 供 JSNative 直接返回
bool ThrowNamed(JSContext* cx, const char* type, const char* message, const char* name) {
  JS::RootedObject global(cx, JS::CurrentGlobalOrNull(cx));
  JS::RootedValue ctor(cx);
  if (!global || !JS_GetProperty(cx, global, type, &ctor) || !ctor.isObject() || !JS::IsConstructor(&ctor.toObject())) {
    JS_ReportErrorUTF8(cx, "%s", message);
    return false;
  }
  JS::RootedValueArray<2> args(cx);
  JSString* text = JS_NewStringCopyUTF8Z(cx, JS::ConstUTF8CharsZ(message, strlen(message)));
  if (!text) {
    return false;
  }
  args[0].setString(text);
  unsigned argc = 1;
  if (name) {
    JSString* nameText = JS_NewStringCopyZ(cx, name);
    if (!nameText) {
      return false;
    }
    args[1].setString(nameText);
    argc = 2;
  }
  JS::RootedObject error(cx);
  if (!JS::Construct(cx, ctor, JS::HandleValueArray::subarray(args, 0, argc), &error)) {
    return false;
  }
  JS::RootedValue value(cx, JS::ObjectValue(*error));
  JS_SetPendingException(cx, value);
  return false;
}

// ReportMicrotask 捕获微任务待决异常并交由 microtaskReporter(global, exception) 上报，忽略上报器自身异常
static void ReportMicrotask(mz_context* mz, JS::HandleObject global) {
  JSContext* cx = mz->cx;
  if (!JS_IsExceptionPending(cx)) {
    return;
  }
  Capture(mz);
  uint32_t value = mz->exception.value;
  mz->exception.value = 0;
  if (!mz->microtaskReporter || !value) {
    mz_release(mz, value);
    return;
  }
  JS::RootedValue reporter(cx, Slot(mz, mz->microtaskReporter));
  if (!reporter.isObject()) {
    mz_release(mz, value);
    return;
  }
  JS::RootedValueArray<2> args(cx);
  args[0].setObject(*global);
  args[1].set(Slot(mz, value));
  mz_release(mz, value);
  JS::RootedValue rval(cx);
  if (!JS::Call(cx, JS::UndefinedHandleValue, reporter, args, &rval)) {
    JS_ClearPendingException(cx);
  }
}

// RunMicrotasks 依次排空微任务队列（JS Promise 任务与 queueMicrotask 嵌入方回调）
// 受 mz->draining 防重入保护；检测到 mz->interrupt 置位时提前中止
void RunMicrotasks(mz_context* mz) {
  JSContext* cx = mz->cx;
  if (mz->draining) {
    return;
  }
  mz->draining = true;
  JS::Rooted<mozilla::Maybe<JS::MicroTask>> task(cx);
  JS::RootedObject global(cx);
  while (JS::HasAnyMicroTasks(cx)) {
    if (mz->interrupt.load()) {
      break;
    }
    task = JS::DequeueNextMicroTask(cx);
    if (!JS::HasAnyMicroTasks(cx)) {
      JS::JobQueueIsEmpty(cx);
    }
    if (task.get().isNothing()) {
      continue;
    }
    if (task.get()->isJS()) {
      global = task.get()->asJS().executionGlobal();
      if (!global) {
        continue;
      }
      JSAutoRealm ar(cx, global);
      if (!JS::RunJSMicroTask(cx, task)) {
        ReportMicrotask(mz, global);
      }
    } else if (task.get()->embedderValue().isObject()) {
      JS::RootedValue fn(cx, task.get()->embedderValue());
      JS::RootedObject callback(cx, &fn.toObject());
      global = JS::GetNonCCWObjectGlobal(callback);
      JSAutoRealm ar(cx, callback);
      JS::RootedValue rval(cx);
      if (!JS::Call(cx, JS::UndefinedHandleValue, fn, JS::HandleValueArray::empty(), &rval)) {
        ReportMicrotask(mz, global);
      }
    }
  }
  mz->draining = false;
}

// HostJobQueue 是使用引擎内微任务队列的宿主任务队列
class HostJobQueue : public JS::JobQueue {
 public:
  explicit HostJobQueue(mz_context* mz) : mz_(mz) {}

  bool getHostDefinedData(JSContext* cx, JS::MutableHandle<JSObject*> incumbentGlobal,
                          JS::MutableHandle<JSObject*> optionalHostDefinedData) const override {
    incumbentGlobal.set(nullptr);
    optionalHostDefinedData.set(nullptr);
    return true;
  }

  bool getHostDefinedGlobal(JSContext* cx, JS::MutableHandle<JSObject*> data) const override { return true; }

  void runJobs(JSContext* cx) override { RunMicrotasks(mz_); }

  bool isDrainingStopped() const override { return false; }

 private:
  // SavedQueue 保存调试器打断时的微任务队列
  class SavedQueue : public JS::JobQueue::SavedJobQueue {
   public:
    SavedQueue(JSContext* cx, js::UniquePtr<JS::SavedMicroTaskQueue> saved) : cx_(cx), saved_(std::move(saved)) {}
    ~SavedQueue() override { JS::RestoreMicroTaskQueue(cx_, std::move(saved_)); }

   private:
    JSContext* cx_;
    js::UniquePtr<JS::SavedMicroTaskQueue> saved_;
  };

  js::UniquePtr<SavedJobQueue> saveJobQueue(JSContext* cx) override {
    js::UniquePtr<JS::SavedMicroTaskQueue> saved = JS::SaveMicroTaskQueue(cx);
    if (!saved) {
      return nullptr;
    }
    return js::MakeUnique<SavedQueue>(cx, std::move(saved));
  }

  mz_context* mz_;
};

static void TrackRejection(JSContext* cx, bool mutedErrors, JS::HandleObject promise,
                           JS::PromiseRejectionHandlingState state, void* data) {
  auto* mz = static_cast<mz_context*>(data);
  mz->rejections.push_back(Rejection{JS::Heap<JSObject*>(promise.get()), state == JS::PromiseRejectionHandlingState::Handled});
}

static bool InterruptCallback(JSContext* cx) {
  auto* mz = static_cast<mz_context*>(JS_GetContextPrivate(cx));
  return !mz->interrupt.load();
}

static void IgnoreWarning(JSContext* cx, JSErrorReport* report) {}

// TrustedSource 从 TrustedScript 登记表读取对象的源码，不是 TrustedScript 时为 nullptr
static bool TrustedSource(JSContext* cx, mz_context* mz, JS::HandleValue value, JS::MutableHandleString out) {
  out.set(nullptr);
  if (!mz->trustedRegistry || !value.isObject()) {
    return true;
  }
  JS::Value regVal = Slot(mz, mz->trustedRegistry);
  if (!regVal.isObject()) {
    return true;
  }
  JS::RootedObject registry(cx, &regVal.toObject());
  JS::RootedValue entry(cx);
  if (!JS::GetWeakMapEntry(cx, registry, value, &entry)) {
    return false;
  }
  if (entry.isString()) {
    out.set(entry.toString());
  }
  return true;
}

// CodeForEvalGets 把 eval 的 TrustedScript 参数解包为源码
static bool CodeForEvalGets(JSContext* cx, JS::HandleObject code, JS::MutableHandle<JSString*> outCode) {
  auto* mz = static_cast<mz_context*>(JS_GetContextPrivate(cx));
  JS::RootedValue value(cx, JS::ObjectValue(*code));
  return TrustedSource(cx, mz, value, outCode);
}

// ContentSecurityPolicyAllows 校验 eval/Function 参数，在开启 Trusted Types 时仅放行 TrustedScript 与无参 Function
static bool ContentSecurityPolicyAllows(JSContext* cx, JS::RuntimeCode kind, JS::Handle<JSString*> codeString,
                                        JS::CompilationType compilationType,
                                        JS::Handle<JS::StackGCVector<JSString*>> parameterStrings,
                                        JS::Handle<JSString*> bodyString,
                                        JS::Handle<JS::StackGCVector<JS::Value>> parameterArgs,
                                        JS::Handle<JS::Value> bodyArg, bool* outCanCompileStrings) {
  auto* mz = static_cast<mz_context*>(JS_GetContextPrivate(cx));
  *outCanCompileStrings = true;
  if (!mz->blockStrings || kind != JS::RuntimeCode::JS || compilationType == JS::CompilationType::Undefined) {
    return true;
  }
  if (compilationType == JS::CompilationType::Function && parameterArgs.empty() && bodyArg.isUndefined()) {
    return true;
  }
  JS::RootedString source(cx);
  if (!TrustedSource(cx, mz, bodyArg, &source)) {
    return false;
  }
  bool allowed = source != nullptr;
  if (compilationType == JS::CompilationType::Function) {
    JS::RootedValue parameter(cx);
    for (size_t index = 0; allowed && index < parameterArgs.length(); index++) {
      parameter = parameterArgs[index];
      if (!TrustedSource(cx, mz, parameter, &source)) {
        return false;
      }
      allowed = source != nullptr;
    }
  }
  *outCanCompileStrings = allowed;
  return true;
}

static const JSSecurityCallbacks SecurityCallbacks = {ContentSecurityPolicyAllows, CodeForEvalGets, nullptr};

// StencilBuildId 是进程内 XDR 编码使用的构建标识
static bool StencilBuildId(JS::BuildIdCharVector* buildId) { return buildId->append("aistudio2api", 12); }

// kStencilCacheLimit 是进程内 XDR 编译缓存的 LRU 上限
static constexpr size_t kStencilCacheLimit = 32;
// kHelperThreadCount 是 SpiderMonkey 后台编译与 GC 辅助线程池的上限
static constexpr size_t kHelperThreadCount = 4;

// StencilCacheEntry 是按最近使用顺序排列的 XDR 缓存条目
struct StencilCacheEntry {
  std::string key;
  std::shared_ptr<JS::TranscodeBuffer> buffer;
};

// stencilMutex 保护 stencilOrder 与 stencilIndex
static std::mutex stencilMutex;
static std::list<StencilCacheEntry> stencilOrder;
static std::unordered_map<std::string, std::list<StencilCacheEntry>::iterator> stencilIndex;

// StencilKey 返回脚本来源名、起始行号、字节长度与双 64 位摘要拼成的短键，不保存完整源码副本
std::string StencilKey(const char* filename, uint32_t line, const char* source, size_t len) {
  uint64_t h1 = 14695981039346656037ULL;
  uint64_t h2 = 0x9e3779b97f4a7c15ULL;
  for (size_t index = 0; index < len; index++) {
    uint64_t byte = static_cast<unsigned char>(source[index]);
    h1 = (h1 ^ byte) * 1099511628211ULL;
    h2 = (h2 ^ (byte + 0x9e3779b97f4a7c15ULL + (h2 << 6) + (h2 >> 2))) * 0xbf58476d1ce4e5b9ULL;
  }
  return std::string(filename ? filename : "") + "|" + std::to_string(line) + "|" + std::to_string(len) + "|" +
         std::to_string(h1) + "|" + std::to_string(h2);
}

std::shared_ptr<JS::TranscodeBuffer> LookupStencilCache(const std::string& key) {
  std::lock_guard<std::mutex> lock(stencilMutex);
  auto found = stencilIndex.find(key);
  if (found != stencilIndex.end()) {
    stencilOrder.splice(stencilOrder.begin(), stencilOrder, found->second);
    return found->second->buffer;
  }
  return nullptr;
}

void StoreStencilCache(const std::string& key, std::shared_ptr<JS::TranscodeBuffer> buffer) {
  std::lock_guard<std::mutex> lock(stencilMutex);
  auto found = stencilIndex.find(key);
  if (found != stencilIndex.end()) {
    found->second->buffer = buffer;
    stencilOrder.splice(stencilOrder.begin(), stencilOrder, found->second);
  } else {
    stencilOrder.push_front(StencilCacheEntry{key, buffer});
    stencilIndex[key] = stencilOrder.begin();
    while (stencilOrder.size() > kStencilCacheLimit) {
      stencilIndex.erase(stencilOrder.back().key);
      stencilOrder.pop_back();
    }
  }
}

// HelperPool 为 SpiderMonkey 维护固定数量的常驻后台工作线程，生命周期持续至进程退出
struct HelperPool {
  std::mutex mu;
  std::condition_variable cv;
  std::deque<JS::HelperThreadTask*> queue;

  void start(size_t count) {
    for (size_t index = 0; index < count; index++) {
      std::thread([this] {
        for (;;) {
          JS::HelperThreadTask* task = nullptr;
          {
            std::unique_lock<std::mutex> lock(mu);
            cv.wait(lock, [this] { return !queue.empty(); });
            task = queue.front();
            queue.pop_front();
          }
          JS::RunHelperThreadTask(task);
        }
      }).detach();
    }
  }

  void push(JS::HelperThreadTask* task) {
    {
      std::lock_guard<std::mutex> lock(mu);
      queue.push_back(task);
    }
    cv.notify_one();
  }
};

static HelperPool* helperPool = nullptr;

static void DispatchHelperTask(JS::HelperThreadTask* task) { helperPool->push(task); }

// AsyncTaskStarted 在主线程发起后台异步任务时记录其所属 VM 编号，供完成回调前恢复对应 VM 宿主状态
static void AsyncTaskStarted(void* closure, JS::Dispatchable* dispatchable) {
  auto* mz = static_cast<mz_context*>(closure);
  std::lock_guard<std::mutex> lock(mz->dispatchMu);
  mz->dispatchableOwner[dispatchable] = mz->activeVMID.load(std::memory_order_acquire);
}

// AsyncTaskFinished 在主线程任务完成或取消时移除归属记录
static void AsyncTaskFinished(void* closure, JS::Dispatchable* dispatchable) {
  auto* mz = static_cast<mz_context*>(closure);
  std::lock_guard<std::mutex> lock(mz->dispatchMu);
  mz->dispatchableOwner.erase(dispatchable);
}

// DispatchToEventLoop 由后台辅助线程将异步任务连同所属 VM 编号入队，释放 dispatchMu 后再回调 Go 唤醒事件循环
static bool DispatchToEventLoop(void* closure, js::UniquePtr<JS::Dispatchable>&& dispatchable) {
  auto* mz = static_cast<mz_context*>(closure);
  {
    std::lock_guard<std::mutex> lock(mz->dispatchMu);
    if (mz->shuttingDown) {
      return false;
    }
    uint64_t owner = 0;
    auto it = mz->dispatchableOwner.find(dispatchable.get());
    if (it != mz->dispatchableOwner.end()) {
      owner = it->second;
    }
    mz->dispatchables.push_back(mz_context::PendingDispatchable{std::move(dispatchable), owner});
    mz->hasDispatchables.store(true, std::memory_order_release);
  }
  mzGoWakeAsync(mz->id);
  return true;
}

static bool DelayedDispatchToEventLoop(void* closure, js::UniquePtr<JS::Dispatchable>&& dispatchable, uint32_t delayMs) {
  if (delayMs == 0) {
    return DispatchToEventLoop(closure, std::move(dispatchable));
  }
  auto* mz = static_cast<mz_context*>(closure);
  auto state = mz->delayedState;
  if (!state) {
    return false;
  }
  {
    std::lock_guard<std::mutex> lock(state->mu);
    if (state->shuttingDown || !state->mz) {
      return false;
    }
  }
  // 极少使用的延迟异步任务（如 Atomics.waitAsync）经共享状态安全转交事件循环线程执行
  JS::Dispatchable* raw = dispatchable.release();
  std::thread([state, raw, delayMs]() {
    std::this_thread::sleep_for(std::chrono::milliseconds(delayMs));
    js::UniquePtr<JS::Dispatchable> task(raw);
    uintptr_t wakeID = 0;
    bool enqueued = false;
    {
      std::lock_guard<std::mutex> delayedLock(state->mu);
      if (!state->shuttingDown && state->mz) {
        mz_context* target = state->mz;
        std::lock_guard<std::mutex> lock(target->dispatchMu);
        if (!target->shuttingDown) {
          uint64_t owner = 0;
          auto it = target->dispatchableOwner.find(task.get());
          if (it != target->dispatchableOwner.end()) {
            owner = it->second;
          }
          target->dispatchables.push_back(mz_context::PendingDispatchable{std::move(task), owner});
          target->hasDispatchables.store(true, std::memory_order_release);
          wakeID = target->id;
          enqueued = true;
        }
      }
    }
    if (enqueued) {
      mzGoWakeAsync(wakeID);
    } else if (task) {
      JS::Dispatchable::ReleaseFailedTask(std::move(task));
    }
  }).detach();
  return true;
}

// DrainDispatchables 在上下文关闭阶段批量换出并中止全部待处理后台异步任务
static void DrainDispatchables(mz_context* mz, JS::Dispatchable::MaybeShuttingDown status) {
  for (;;) {
    std::deque<mz_context::PendingDispatchable> batch;
    {
      std::lock_guard<std::mutex> lock(mz->dispatchMu);
      if (mz->dispatchables.empty()) {
        mz->hasDispatchables.store(false, std::memory_order_release);
        break;
      }
      batch.swap(mz->dispatchables);
      mz->hasDispatchables.store(false, std::memory_order_release);
    }
    while (!batch.empty()) {
      auto entry = std::move(batch.front());
      batch.pop_front();
      JS::Dispatchable::Run(mz->cx, std::move(entry.task), status);
    }
  }
}

extern "C" bool mz_peek_dispatchable(mz_context* mz, uint64_t* out_vm_id) {
  if (!mz || !mz->cx || !mz->hasDispatchables.load(std::memory_order_acquire)) {
    return false;
  }
  std::lock_guard<std::mutex> lock(mz->dispatchMu);
  if (mz->dispatchables.empty()) {
    mz->hasDispatchables.store(false, std::memory_order_release);
    return false;
  }
  if (out_vm_id) {
    *out_vm_id = mz->dispatchables.front().vmID;
  }
  return true;
}

extern "C" bool mz_run_next_dispatchable(mz_context* mz, bool shutting_down) {
  if (!mz || !mz->cx) {
    return false;
  }
  js::UniquePtr<JS::Dispatchable> task;
  {
    std::lock_guard<std::mutex> lock(mz->dispatchMu);
    if (mz->dispatchables.empty()) {
      mz->hasDispatchables.store(false, std::memory_order_release);
      return false;
    }
    task = std::move(mz->dispatchables.front().task);
    mz->dispatchables.pop_front();
    if (mz->dispatchables.empty()) {
      mz->hasDispatchables.store(false, std::memory_order_release);
    }
  }
  auto status = shutting_down ? JS::Dispatchable::ShuttingDown : JS::Dispatchable::NotShuttingDown;
  JS::Dispatchable::Run(mz->cx, std::move(task), status);
  if (!shutting_down) {
    RunMicrotasks(mz);
    JS::ClearKeptObjects(mz->cx);
  }
  return true;
}

static std::once_flag mzInitOnce;
static const char* mzInitErr = nullptr;

extern "C" const char* mz_init(void) {
  std::call_once(mzInitOnce, []() {
    JS::SetProcessBuildIdOp(StencilBuildId);
    mzInitErr = JS_InitWithFailureDiagnostic();
    if (!mzInitErr) {
      helperPool = new HelperPool();
      helperPool->start(kHelperThreadCount);
      JS::SetHelperThreadTaskCallback(DispatchHelperTask, kHelperThreadCount, 512 * 1024);
    }
  });
  return mzInitErr;
}

// selfHostedMutex 保护进程内复用的自托管脚本编码缓存，生命周期持续至进程退出
static std::mutex selfHostedMutex;
static std::vector<uint8_t> selfHostedCache;

static bool WriteSelfHostedCache(JSContext*, JS::SelfHostedCache cache) {
  selfHostedCache.assign(cache.begin(), cache.end());
  return true;
}

extern "C" mz_context* mz_context_new(uintptr_t id, uint32_t heap_bytes, size_t stack_quota, const char* locale) {
  JSContext* cx = JS_NewContext(heap_bytes ? heap_bytes : JS::DefaultHeapMaxBytes);
  if (!cx) {
    return nullptr;
  }
  auto* mz = new mz_context();
  mz->cx = cx;
  mz->id = id;
  mz->delayedState = std::make_shared<mz_context::DelayedDispatchState>();
  mz->delayedState->mz = mz;
  JS_SetContextPrivate(cx, mz);
  if (stack_quota) {
    JS_SetNativeStackQuota(cx, JS::NativeStackSize(stack_quota));
  }
  bool selfHostedOK = false;
  {
    std::lock_guard<std::mutex> lock(selfHostedMutex);
    if (selfHostedCache.empty()) {
      selfHostedOK = JS::InitSelfHostedCode(cx, nullptr, WriteSelfHostedCache);
    } else {
      selfHostedOK =
          JS::InitSelfHostedCode(cx, JS::SelfHostedCache(selfHostedCache.data(), selfHostedCache.size()), nullptr);
    }
  }
  if (!selfHostedOK) {
    JS_DestroyContext(cx);
    delete mz;
    return nullptr;
  }
  mz->jobQueue = new HostJobQueue(mz);
  JS::SetJobQueue(cx, mz->jobQueue);
  JS::InitAsyncTaskCallbacks(cx, DispatchToEventLoop, DelayedDispatchToEventLoop, AsyncTaskStarted, AsyncTaskFinished, mz);
  JS::SetPromiseRejectionTrackerCallback(cx, TrackRejection, mz);
  JS_AddInterruptCallback(cx, InterruptCallback);
  JS_AddExtraGCRootsTracer(cx, TraceRoots, mz);
  JS::SetWarningReporter(cx, IgnoreWarning);
  JS_SetSecurityCallbacks(cx, &SecurityCallbacks);
  JS::ContextOptionsRef(cx).setAsyncStackCaptureDebuggeeOnly(true);
  JS_SetGCParameter(cx, JSGC_MIN_NURSERY_BYTES, 64 * 1024);
  JS_SetGCParameter(cx, JSGC_MAX_NURSERY_BYTES, 4 * 1024 * 1024);
  JS_SetGCParameter(cx, JSGC_MIN_EMPTY_CHUNK_COUNT, 0);
  if (locale && *locale) {
    JS_SetDefaultLocale(JS_GetRuntime(cx), locale);
  }
  return mz;
}

// mz_context_free 须按顺序执行：置位关闭并排空异步任务 -> 清空根表并移除 GC Tracer -> 销毁上下文与队列
extern "C" void mz_context_free(mz_context* mz) {
  if (!mz) {
    return;
  }
  if (mz->delayedState) {
    std::lock_guard<std::mutex> delayedLock(mz->delayedState->mu);
    mz->delayedState->shuttingDown = true;
    mz->delayedState->mz = nullptr;
  }
  {
    std::lock_guard<std::mutex> lock(mz->dispatchMu);
    mz->shuttingDown = true;
  }
  DrainDispatchables(mz, JS::Dispatchable::ShuttingDown);
  JS::ShutdownAsyncTasks(mz->cx);
  {
    std::lock_guard<std::mutex> lock(mz->dispatchMu);
    mz->dispatchableOwner.clear();
  }
  for (auto& slot : mz->slots) {
    slot = JS::UndefinedValue();
  }
  for (auto& rejection : mz->rejections) {
    rejection.promise = nullptr;
  }
  JS_RemoveExtraGCRootsTracer(mz->cx, TraceRoots, mz);
  mz->slots.clear();
  mz->slotAlive.clear();
  mz->freeSlots.clear();
  mz->rejections.clear();
  JS_DestroyContext(mz->cx);
  delete mz->jobQueue;
  delete mz;
}
