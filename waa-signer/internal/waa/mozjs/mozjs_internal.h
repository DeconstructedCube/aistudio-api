// mozjs_internal.h 声明 mozjs 内部各翻译单元共享的结构体、全局类与函数
#ifndef MOZJS_INTERNAL_H
#define MOZJS_INTERNAL_H

#include "mozjs.h"
#include "clock.h"

#include <atomic>
#include <cstdint>
#include <deque>
#include <memory>
#include <mutex>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include "jsapi.h"
#include "jsfriendapi.h"
#include "js/Array.h"
#include "js/CallAndConstruct.h"
#include "js/CharacterEncoding.h"
#include "js/Object.h"
#include "js/Promise.h"
#include "js/PropertyAndElement.h"
#include "js/PropertyDescriptor.h"
#include "js/Proxy.h"
#include "js/Realm.h"
#include "js/String.h"
#include "js/Transcoding.h"
#include "js/Wrapper.h"

#ifdef _WIN32
#  include <windows.h>
#endif

extern "C" bool mzGoNative(uintptr_t id, int32_t native, mz_call* call);
extern "C" void mzGoWakeAsync(uintptr_t id);
extern "C" void mozjs_set_camou_locale(const char* locale);
extern "C" bool mozjs_delete_global_property(JSContext* cx, JSObject* global, JS::HandleId id);

class HostJobQueue;

// Rejection 记录一次 Promise 拒绝跟踪事件，promise 由 TraceRoots 保持 GC 存活
struct Rejection {
  JS::Heap<JSObject*> promise;
  bool handled;
};

// CapturedException 保存失败调用捕获的异常，line 与 column 为 1 起始，value 非 0 时为根表句柄
struct CapturedException {
  std::string message;
  std::string stack;
  std::string filename;
  uint32_t line = 0;
  uint32_t column = 0;
  uint32_t value = 0;
  bool present = false;
};

// mz_context 持有单个 JSContext 及其根表、微任务、异步派发队列与宿主状态
// 线程与锁归属：
// - interrupt 与 activeVMID 为原子字段，供跨线程中断与定向中断核对
// - dispatchables 与 shuttingDown 由 dispatchMu 保护，供后台辅助线程入队与主线程排空
// - 其余字段绑定创建它的锁定 OS 线程；slots 与 rejections 由 TraceRoots 参与 GC 追踪
struct mz_context {
  JSContext* cx = nullptr;
  uintptr_t id = 0;
  // slots 为 1 起始句柄对应的根表（handle = index + 1），freeSlots 保存已回收的 0 起始下标，slotAlive 防止重复释放
  std::deque<JS::Heap<JS::Value>> slots;
  std::vector<uint8_t> slotAlive;
  std::vector<uint32_t> freeSlots;
  std::deque<Rejection> rejections;
  HostJobQueue* jobQueue = nullptr;
  uint32_t microtaskReporter = 0;
  uint32_t trustedRegistry = 0;
  uint32_t anchorGlobal = 0;
  uint32_t emptyArr = 0;
  // atomCache 以进程级只读 MemberSpec/CtorSpec 字符串地址为键缓存本上下文原子句柄
  std::unordered_map<const std::string*, uint32_t> atomCache;
  bool blockStrings = false;
  // draining 防止微任务排空期间（如回调或异常上报触发检查点）重入 RunMicrotasks
  bool draining = false;
  // listenerDepth 记录嵌套的 HostCallListener 层数，仅在最外层返回时执行微任务检查点
  uint32_t listenerDepth = 0;
  // scriptDispatchDepth 记录页面经 WebIDL 方法或 setter 同步进入宿主的 C++ 嵌套层数，由 RAII 维护不受中断泄漏
  uint32_t scriptDispatchDepth = 0;
  // resolving 防止标准类或惰性全局属性解析期间访问全局对象重入 WindowResolve
  bool resolving = false;
  // interrupt 由任意线程经中断接口置位，JSContext 线程在中断回调与微任务循环中轮询
  std::atomic<bool> interrupt{false};
  // activeVMID 记录当前在共享上下文中运行的 VM 编号，供跨线程定向中断核对
  std::atomic<uint64_t> activeVMID{0};
  std::string throwFile;
  uint32_t throwLine = 0;
  uint32_t throwColumn = 0;
  CapturedException exception;
  // dispatchMu 保护 dispatchables、dispatchableOwner 与 shuttingDown，协调后台线程（如 Wasm 异步编译）入队、归属 VM 查找与关闭排空
  struct PendingDispatchable {
    js::UniquePtr<JS::Dispatchable> task;
    uint64_t vmID;
  };
  std::mutex dispatchMu;
  std::deque<PendingDispatchable> dispatchables;
  std::unordered_map<JS::Dispatchable*, uint64_t> dispatchableOwner;
  std::atomic<bool> hasDispatchables{false};
  bool shuttingDown = false;
  // delayedState 由 DelayedDispatchToEventLoop 的分离线程共享持有，避免上下文释放后悬垂访问 mz_context*
  struct DelayedDispatchState {
    std::mutex mu;
    bool shuttingDown = false;
    mz_context* mz = nullptr;
  };
  std::shared_ptr<DelayedDispatchState> delayedState;
};

struct mz_call {
  JSContext* cx;
  JS::CallArgs* args;
  mz_context* mz;
};

// LazyKeyFilter 是 4096 位布隆过滤器（3 组 12 位 FNV-1a 探针），用于快速排除未登记的全局名或原型成员名
struct LazyKeyFilter {
  uint64_t bits[64] = {};

  static uint64_t hashChars(const unsigned char* data, size_t len) {
    uint64_t h = 14695981039346656037ULL;
    for (size_t index = 0; index < len; index++) {
      h = (h ^ data[index]) * 1099511628211ULL;
    }
    return h;
  }

  static uint64_t hashChars16(const char16_t* data, size_t len) {
    uint64_t h = 14695981039346656037ULL;
    for (size_t index = 0; index < len; index++) {
      h = (h ^ static_cast<uint64_t>(data[index])) * 1099511628211ULL;
    }
    return h;
  }

  void add(uint64_t h) {
    uint32_t b1 = static_cast<uint32_t>(h) & 4095U;
    uint32_t b2 = static_cast<uint32_t>(h >> 12) & 4095U;
    uint32_t b3 = static_cast<uint32_t>(h >> 24) & 4095U;
    bits[b1 >> 6] |= (1ULL << (b1 & 63U));
    bits[b2 >> 6] |= (1ULL << (b2 & 63U));
    bits[b3 >> 6] |= (1ULL << (b3 & 63U));
  }

  bool mightContain(uint64_t h) const {
    uint32_t b1 = static_cast<uint32_t>(h) & 4095U;
    uint32_t b2 = static_cast<uint32_t>(h >> 12) & 4095U;
    uint32_t b3 = static_cast<uint32_t>(h >> 24) & 4095U;
    return (bits[b1 >> 6] & (1ULL << (b1 & 63U))) &&
           (bits[b2 >> 6] & (1ULL << (b2 & 63U))) &&
           (bits[b3 >> 6] & (1ULL << (b3 & 63U)));
  }
};

// WebIDLValKind 表示常量原型成员的预解码值类型，WEBIDL_VAL_JS 表示回退至 JS 侧 dispatchDecode 解码
enum WebIDLValKind : uint8_t {
  WEBIDL_VAL_UNDEF = 0,
  WEBIDL_VAL_NULL = 1,
  WEBIDL_VAL_BOOL = 2,
  WEBIDL_VAL_NUM = 3,
  WEBIDL_VAL_STR = 4,
  WEBIDL_VAL_JS = 5,
};

// FastMemberKind 标识可在 C++ 跳板入口直接完成的无副作用高频成员，接收者或状态不匹配时回退至宿主 JS 派发
enum FastMemberKind : uint8_t {
  FAST_NONE = 0,
  FAST_WINDOW_WINDOW = 1,
  FAST_WINDOW_SELF = 2,
  FAST_WINDOW_PERFORMANCE = 3,
  FAST_WINDOW_DOCUMENT = 4,
  FAST_DOCUMENT_HIDDEN = 5,
  FAST_PERFORMANCE_NOW = 6,
};

// WindowFastFlags 记录 Window 槽 +6 的快路径校验与失效位：
// 首读经完整路径校验（防止 Profile 覆盖误入快路径）；带 setter 的 self/performance 被赋值后永久置脏位并停止缓存回填
// 约束：FAST_FLAG_DOC_HIDDEN_SET/TRUE 缓存首次读到的值，改变文档可见性的宿主代码须清除这两位
enum WindowFastFlags : int32_t {
  FAST_FLAG_SELF_DIRTY = 1 << 0,
  FAST_FLAG_PERF_DIRTY = 1 << 1,
  FAST_FLAG_WINDOW_VERIFIED = 1 << 2,
  FAST_FLAG_WINDOW_DIRTY = 1 << 3,
  FAST_FLAG_SELF_VERIFIED = 1 << 4,
  FAST_FLAG_DOC_DIRTY = 1 << 5,
  FAST_FLAG_DOC_HIDDEN_SET = 1 << 6,
  FAST_FLAG_DOC_HIDDEN_TRUE = 1 << 7,
  FAST_FLAG_PERF_VERIFIED = 1 << 8,
};

inline int32_t GetWindowFastFlags(JSObject* win) {
  JS::Value v = JS::GetReservedSlot(win, JSCLASS_GLOBAL_SLOT_COUNT + 6);
  return v.isInt32() ? v.toInt32() : 0;
}

inline void SetWindowFastFlag(JSObject* win, int32_t bit) {
  int32_t flags = GetWindowFastFlags(win) | bit;
  JS::SetReservedSlot(win, JSCLASS_GLOBAL_SLOT_COUNT + 6, JS::Int32Value(flags));
}

struct ScopedDepth {
  uint32_t* depth;
  ScopedDepth(uint32_t* d, bool active) : depth(active ? d : nullptr) {
    if (depth) {
      (*depth)++;
    }
  }
  ~ScopedDepth() {
    if (depth) {
      (*depth)--;
    }
  }
};

// MemberSpec 是进程内只读共享的单条 WebIDL 成员元信息，注册后不可变且生命周期持续至进程退出
// kind 取值：'a' 访问器、'm' 方法、'v' 数据值、'i' 构造器引用；attrs 为 JSPROP_* 位掩码
struct MemberSpec {
  std::string iface;
  std::string name;
  std::string fnName;
  std::string setterName;
  std::string sourceName;
  std::string valStr;
  double valNum = 0;
  uint8_t kind = 0;  // 'a', 'm', 'v', 'i'
  uint8_t attrs = 0;
  uint8_t getterLen = 0;
  uint8_t setterLen = 1;
  uint8_t methodLen = 0;
  uint8_t requiredArity = 0;
  uint8_t valKind = WEBIDL_VAL_UNDEF;
  uint8_t fastKind = FAST_NONE;
  bool valBool = false;
  bool hasGetter = false;
  bool hasSetter = false;
  bool isPromise = false;
  bool isOverloaded = false;
  bool isStatic = false;
};

// ProtoSpec 是进程内只读共享的接口原型成员表，注册后不可变且生命周期持续至进程退出
struct ProtoSpec {
  std::string iface;
  std::vector<MemberSpec> members;
  std::unordered_map<std::string, uint32_t> byName;
  LazyKeyFilter filter;
};

// CtorSpec 是进程内只读共享的 WebIDL 构造器元信息，注册后不可变且生命周期持续至进程退出
struct CtorSpec {
  std::string name;
  std::string callBehavior;
  std::string constructBehavior;
};

// LazyProtoData 挂在 LazyProtoClass 槽 0，归该原型对象所有并由 LazyProtoFinalize 释放
// spec 指向进程级只读 ProtoSpec；deleted 按需分配，记录已被 delete 的成员下标以防再次物化
struct LazyProtoData {
  const ProtoSpec* spec = nullptr;
  std::unordered_set<uint32_t>* deleted = nullptr;
};

// context_roots.cpp
extern const JSClass WindowClass;
uint64_t HashLinearString(JSLinearString* linear);
void ClearWindowCacheSlots(JSObject* object);
void ClearWindowSlots(JSObject* object);
uint32_t Keep(mz_context* mz, const JS::Value& value);
JS::Value Slot(mz_context* mz, uint32_t handle);
void TraceRoots(JSTracer* trc, void* data);
char* CopyString(const char* data, size_t len);
bool EncodeUTF8(JSContext* cx, JS::HandleString str, std::string* out);
bool ToJS(mz_context* mz, JSContext* cx, const mz_value& value, JS::MutableHandleValue out);
bool FromJS(mz_context* mz, JSContext* cx, JS::HandleValue value, mz_value* out);
void SetCapturedError(mz_context* mz, const char* message);
bool WindowResolve(JSContext* cx, JS::HandleObject object, JS::HandleId id, bool* resolved);
bool WindowEnumerate(JSContext* cx, JS::HandleObject object, JS::MutableHandleIdVector properties, bool enumerableOnly);
void WindowFinalize(JS::GCContext* gcx, JSObject* object);

// host_window.cpp
bool HostLazyGlobals(JSContext* cx, unsigned argc, JS::Value* vp);
bool HostHasOwn(JSContext* cx, unsigned argc, JS::Value* vp);
bool HostResolveStandard(JSContext* cx, unsigned argc, JS::Value* vp);
bool HostStdClassNames(JSContext* cx, unsigned argc, JS::Value* vp);
bool HostArrayProtoValues(JSContext* cx, unsigned argc, JS::Value* vp);
bool HostSetNonLive(JSContext* cx, unsigned argc, JS::Value* vp);
bool HostSetRealmClock(JSContext* cx, unsigned argc, JS::Value* vp);

// webidl_trampolines.cpp
uint8_t ClassifyFastMember(const std::string& iface, const std::string& name, uint8_t kind, bool isStatic);
const ProtoSpec* FindProtoSpec(const std::string& iface);
void RegisterProtoSpecIfAbsent(const std::string& iface, std::unique_ptr<ProtoSpec> spec);
const MemberSpec* InternMemberSpec(const std::string& key, MemberSpec&& spec);
const CtorSpec* InternCtorSpec(const std::string& name, const std::string& callBeh, const std::string& constructBeh);
bool LinearToStdString(JSContext* cx, JSLinearString* linear, std::string* out);
JSString* AtomString(JSContext* cx, const std::string& s);
bool SetAtomArg(JSContext* cx, JS::MutableHandleValue slot, const std::string& text);
bool ArgToStdString(JSContext* cx, JS::HandleValue v, std::string* out);
bool WebIDLGetterTrampoline(JSContext* cx, unsigned argc, JS::Value* vp);
bool WebIDLSetterTrampoline(JSContext* cx, unsigned argc, JS::Value* vp);
bool WebIDLMethodTrampoline(JSContext* cx, unsigned argc, JS::Value* vp);
bool WebIDLStaticGetterTrampoline(JSContext* cx, unsigned argc, JS::Value* vp);
bool WebIDLStaticMethodTrampoline(JSContext* cx, unsigned argc, JS::Value* vp);
bool WebIDLCtorTrampoline(JSContext* cx, unsigned argc, JS::Value* vp);
bool RealmFnTrampoline(JSContext* cx, unsigned argc, JS::Value* vp);
JSObject* NewWebIDLFunction(JSContext* cx, JSNative native, unsigned nargs, unsigned flags, const char* name,
                            const void* specPtr, JS::HandleValue dispatch);

// webidl_lazy_proto.cpp
bool ReadStringProp(JSContext* cx, JS::HandleObject obj, const char* prop, std::string* out);
bool HostHasProtoSpec(JSContext* cx, unsigned argc, JS::Value* vp);
bool HostRegisterProtoSpec(JSContext* cx, unsigned argc, JS::Value* vp);
bool HostNewLazyProto(JSContext* cx, unsigned argc, JS::Value* vp);
bool HostSetLazyProtoCtor(JSContext* cx, unsigned argc, JS::Value* vp);
bool HostMakeWebIDLGetter(JSContext* cx, unsigned argc, JS::Value* vp);
bool HostMakeWebIDLSetter(JSContext* cx, unsigned argc, JS::Value* vp);
bool HostMakeWebIDLMethod(JSContext* cx, unsigned argc, JS::Value* vp);
bool HostMakeWebIDLCtor(JSContext* cx, unsigned argc, JS::Value* vp);
bool HostMakeRealmFn(JSContext* cx, unsigned argc, JS::Value* vp);
bool HostWebIDLSource(JSContext* cx, unsigned argc, JS::Value* vp);

// runtime_async.cpp
void FrameLocation(JSContext* cx, JS::HandleObject stack, std::string* file, uint32_t* line, uint32_t* column);
void Capture(mz_context* mz);
bool ThrowNamed(JSContext* cx, const char* type, const char* message, const char* name);
void RunMicrotasks(mz_context* mz);
std::string StencilKey(const char* filename, uint32_t line, const char* source, size_t len);
std::shared_ptr<JS::TranscodeBuffer> LookupStencilCache(const std::string& key);
void StoreStencilCache(const std::string& key, std::shared_ptr<JS::TranscodeBuffer> buffer);

#endif
