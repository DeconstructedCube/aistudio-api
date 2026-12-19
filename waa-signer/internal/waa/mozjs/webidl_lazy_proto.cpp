// webidl_lazy_proto.cpp 实现 LazyProtoClass 惰性原型及 WebIDL 跳板/源码宿主原生函数
#include "mozjs_internal.h"

#include <utility>

#include "js/Conversions.h"

static bool LazyProtoResolve(JSContext* cx, JS::HandleObject obj, JS::HandleId id, bool* resolved);
static bool LazyProtoEnumerate(JSContext* cx, JS::HandleObject obj, JS::MutableHandleIdVector properties,
                               bool enumerableOnly);
static bool LazyProtoDelProperty(JSContext* cx, JS::HandleObject obj, JS::HandleId id, JS::ObjectOpResult& result);
static void LazyProtoFinalize(JS::GCContext* gcx, JSObject* obj);

static const JSClassOps LazyProtoClassOps = {
    .delProperty = LazyProtoDelProperty,
    .newEnumerate = LazyProtoEnumerate,
    .resolve = LazyProtoResolve,
    .finalize = LazyProtoFinalize,
};

// LazyProtoClass 通过 C++ resolve/newEnumerate/delProperty 惰性物化 WebIDL 原型字符串成员（不含 @@ 符号成员）
// 4 个保留槽约定（JSCLASS_FOREGROUND_FINALIZE 确保槽 0 在主线程释放）：
// - 槽 0：LazyProtoData*；槽 1：派发数组 [get, set, method, staticGet, staticMethod, ctor, decode]
// - 槽 2：接口构造器（解析 constructor 时使用，可由 HostSetLazyProtoCtor 回填）；槽 3：缓存的 entries 方法对象
static const JSClass LazyProtoClass = {"Object", JSCLASS_HAS_RESERVED_SLOTS(4) | JSCLASS_FOREGROUND_FINALIZE,
                                       &LazyProtoClassOps};

static void LazyProtoFinalize(JS::GCContext* gcx, JSObject* obj) {
  JS::Value slot = JS::GetReservedSlot(obj, 0);
  if (!slot.isUndefined()) {
    auto* data = static_cast<LazyProtoData*>(slot.toPrivate());
    delete data->deleted;
    delete data;
    JS::SetReservedSlot(obj, 0, JS::UndefinedValue());
  }
}

// LazyProtoDelProperty 记录被删的原型成员下标，防止后续访问或枚举再次物化已删除属性
static bool LazyProtoDelProperty(JSContext* cx, JS::HandleObject obj, JS::HandleId id, JS::ObjectOpResult& result) {
  if (id.isString()) {
    JS::Value slot = JS::GetReservedSlot(obj, 0);
    if (!slot.isUndefined()) {
      auto* data = static_cast<LazyProtoData*>(slot.toPrivate());
      const ProtoSpec* spec = data->spec;
      if (spec && spec->filter.mightContain(HashLinearString(id.toLinearString()))) {
        std::string key;
        if (LinearToStdString(cx, id.toLinearString(), &key)) {
          auto it = spec->byName.find(key);
          if (it != spec->byName.end()) {
            if (!data->deleted) {
              data->deleted = new std::unordered_set<uint32_t>();
            }
            data->deleted->insert(it->second);
          }
        }
      }
    }
  }
  return result.succeed();
}

static bool LazyProtoResolve(JSContext* cx, JS::HandleObject obj, JS::HandleId id, bool* resolved) {
  *resolved = false;
  if (!id.isString()) {
    return true;
  }
  JS::Value slot = JS::GetReservedSlot(obj, 0);
  if (slot.isUndefined()) {
    return true;
  }
  auto* data = static_cast<LazyProtoData*>(slot.toPrivate());
  const ProtoSpec* spec = data->spec;
  if (!spec || !spec->filter.mightContain(HashLinearString(id.toLinearString()))) {
    return true;
  }
  std::string key;
  if (!LinearToStdString(cx, id.toLinearString(), &key)) {
    return false;
  }
  auto it = spec->byName.find(key);
  if (it == spec->byName.end()) {
    return true;
  }
  uint32_t idx = it->second;
  if (data->deleted && data->deleted->count(idx)) {
    return true;
  }
  const MemberSpec& m = spec->members[idx];
  JSAutoRealm ar(cx, obj);
  JS::RootedObject dispatchArr(cx, &JS::GetReservedSlot(obj, 1).toObject());
  unsigned attrs = static_cast<unsigned>(m.attrs) | JSPROP_RESOLVING;

  if (m.kind == 'i') {
    JS::RootedValue ctorVal(cx, JS::GetReservedSlot(obj, 2));
    if (!JS_DefinePropertyById(cx, obj, id, ctorVal, attrs)) {
      return false;
    }
    *resolved = true;
    return true;
  }
  if (m.kind == 'v') {
    JS::RootedValue val(cx);
    switch (m.valKind) {
      case WEBIDL_VAL_UNDEF:
        val.setUndefined();
        break;
      case WEBIDL_VAL_NULL:
        val.setNull();
        break;
      case WEBIDL_VAL_BOOL:
        val.setBoolean(m.valBool);
        break;
      case WEBIDL_VAL_NUM:
        val.setNumber(m.valNum);
        break;
      case WEBIDL_VAL_STR: {
        JSString* s = JS_NewStringCopyUTF8N(cx, JS::UTF8Chars(m.valStr.data(), m.valStr.size()));
        if (!s) {
          return false;
        }
        val.setString(s);
        break;
      }
      default: {
        JS::RootedValue decodeFn(cx);
        if (!JS_GetElement(cx, dispatchArr, 6, &decodeFn)) {
          return false;
        }
        JS::RootedValueArray<2> dargs(cx);
        if (!SetAtomArg(cx, dargs[0], spec->iface) || !SetAtomArg(cx, dargs[1], m.name)) {
          return false;
        }
        if (!JS::Call(cx, JS::UndefinedHandleValue, decodeFn, dargs, &val)) {
          return false;
        }
        break;
      }
    }
    if (!JS_DefinePropertyById(cx, obj, id, val, attrs)) {
      return false;
    }
    *resolved = true;
    return true;
  }
  if (m.kind == 'm') {
    JS::RootedObject fnObj(cx);
    if (m.name == "entries") {
      JS::Value cached = JS::GetReservedSlot(obj, 3);
      if (cached.isObject()) {
        fnObj = &cached.toObject();
      }
    }
    if (!fnObj) {
      JS::RootedValue callFn(cx);
      if (!JS_GetElement(cx, dispatchArr, 2, &callFn)) {
        return false;
      }
      fnObj = NewWebIDLFunction(cx, WebIDLMethodTrampoline, m.methodLen, 0, m.fnName.c_str(), &m, callFn);
      if (!fnObj) {
        return false;
      }
      if (m.name == "entries") {
        JS::SetReservedSlot(obj, 3, JS::ObjectValue(*fnObj));
      }
    }
    if (!JS_DefinePropertyById(cx, obj, id, fnObj, attrs)) {
      return false;
    }
    *resolved = true;
    return true;
  }
  if (m.kind == 'a') {
    JS::RootedObject getterObj(cx);
    JS::RootedObject setterObj(cx);
    if (m.hasGetter) {
      JS::RootedValue getFn(cx);
      if (!JS_GetElement(cx, dispatchArr, 0, &getFn)) {
        return false;
      }
      getterObj = NewWebIDLFunction(cx, WebIDLGetterTrampoline, m.getterLen, 0, m.fnName.c_str(), &m, getFn);
      if (!getterObj) {
        return false;
      }
    }
    if (m.hasSetter) {
      JS::RootedValue setFn(cx);
      if (!JS_GetElement(cx, dispatchArr, 1, &setFn)) {
        return false;
      }
      setterObj = NewWebIDLFunction(cx, WebIDLSetterTrampoline, m.setterLen, 0, m.setterName.c_str(), &m, setFn);
      if (!setterObj) {
        return false;
      }
    }
    unsigned accAttrs = (attrs & ~(JSPROP_READONLY));
    if (!JS_DefinePropertyById(cx, obj, id, getterObj, setterObj, accAttrs)) {
      return false;
    }
    *resolved = true;
    return true;
  }
  return true;
}

static bool LazyProtoEnumerate(JSContext* cx, JS::HandleObject obj, JS::MutableHandleIdVector properties,
                               bool enumerableOnly) {
  JS::Value slot = JS::GetReservedSlot(obj, 0);
  if (slot.isUndefined()) {
    return true;
  }
  auto* data = static_cast<LazyProtoData*>(slot.toPrivate());
  const ProtoSpec* spec = data->spec;
  if (!spec) {
    return true;
  }
  JS::RootedId id(cx);
  JS::RootedString nameStr(cx);
  JS::Rooted<mozilla::Maybe<JS::PropertyDescriptor>> desc(cx);
  for (uint32_t i = 0; i < spec->members.size(); i++) {
    if (data->deleted && data->deleted->count(i)) {
      continue;
    }
    const MemberSpec& m = spec->members[i];
    nameStr = AtomString(cx, m.name);
    if (!nameStr || !JS_StringToId(cx, nameStr, &id)) {
      return false;
    }
    bool hasOwn = false;
    if (!JS_AlreadyHasOwnPropertyById(cx, obj, id, &hasOwn)) {
      return false;
    }
    if (hasOwn) {
      if (!enumerableOnly) {
        if (!properties.append(id)) {
          return false;
        }
      } else {
        if (!JS_GetOwnPropertyDescriptorById(cx, obj, id, &desc)) {
          return false;
        }
        if (desc.isSome() && desc->enumerable()) {
          if (!properties.append(id)) {
            return false;
          }
        }
      }
    } else {
      if (!enumerableOnly || (m.attrs & JSPROP_ENUMERATE)) {
        if (!properties.append(id)) {
          return false;
        }
      }
    }
  }
  return true;
}

bool ReadStringProp(JSContext* cx, JS::HandleObject obj, const char* prop, std::string* out) {
  JS::RootedValue v(cx);
  if (!JS_GetProperty(cx, obj, prop, &v)) {
    return false;
  }
  if (v.isString()) {
    JSLinearString* lin = JS_EnsureLinearString(cx, v.toString());
    if (!lin) {
      return false;
    }
    return LinearToStdString(cx, lin, out);
  }
  out->clear();
  return true;
}

// FlagsToAttrs 将形状表描述符标志串（c/e/w）转为 JSPROP_* 位掩码
static uint8_t FlagsToAttrs(const std::string& flags, bool isAccessor) {
  uint8_t attrs = 0;
  if (flags.find('c') == std::string::npos) {
    attrs |= JSPROP_PERMANENT;
  }
  if (flags.find('e') != std::string::npos) {
    attrs |= JSPROP_ENUMERATE;
  }
  if (!isAccessor && flags.find('w') == std::string::npos) {
    attrs |= JSPROP_READONLY;
  }
  return attrs;
}

bool HostHasProtoSpec(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  std::string iface;
  if (args.length() >= 1 && args[0].isString()) {
    JSLinearString* lin = JS_EnsureLinearString(cx, args[0].toString());
    if (!lin || !LinearToStdString(cx, lin, &iface)) {
      return false;
    }
  }
  args.rval().setBoolean(FindProtoSpec(iface) != nullptr);
  return true;
}

// HostRegisterProtoSpec 将接口字符串成员表编译为进程级只读 ProtoSpec（不含 @@ 符号成员与报错条目）
// 参数：(iface, membersArr[, promiseMap[, overloadedMap]])，已注册时直接返回 true
bool HostRegisterProtoSpec(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  std::string iface;
  JSLinearString* ifaceLin = JS_EnsureLinearString(cx, args[0].toString());
  if (!ifaceLin || !LinearToStdString(cx, ifaceLin, &iface)) {
    return false;
  }
  if (FindProtoSpec(iface) != nullptr) {
    args.rval().setBoolean(true);
    return true;
  }
  JS::RootedObject arr(cx, &args[1].toObject());
  JS::RootedObject promiseObj(cx, args.length() >= 3 && args[2].isObject() ? &args[2].toObject() : nullptr);
  JS::RootedObject overloadedObj(cx, args.length() >= 4 && args[3].isObject() ? &args[3].toObject() : nullptr);
  uint32_t len = 0;
  if (!JS::GetArrayLength(cx, arr, &len)) {
    return false;
  }
  auto spec = std::make_unique<ProtoSpec>();
  spec->iface = iface;
  spec->members.reserve(len);
  JS::RootedValue elem(cx);
  JS::RootedValue propVal(cx);
  for (uint32_t i = 0; i < len; i++) {
    if (!JS_GetElement(cx, arr, i, &elem) || !elem.isObject()) {
      return false;
    }
    JS::RootedObject entry(cx, &elem.toObject());
    if (!JS_GetProperty(cx, entry, "err", &propVal)) {
      return false;
    }
    if (JS::ToBoolean(propVal)) {
      continue;
    }
    std::string name, kindStr, flagsStr;
    if (!ReadStringProp(cx, entry, "n", &name) || !ReadStringProp(cx, entry, "k", &kindStr)) {
      return false;
    }
    if (name.size() >= 2 && name[0] == '@' && name[1] == '@') {
      continue;
    }
    if (kindStr.empty()) {
      continue;
    }
    uint8_t kind = static_cast<uint8_t>(kindStr[0]);
    if (kind != 'v' && kind != 'm' && kind != 'a' && !(kind == 'i' && name == "constructor")) {
      continue;
    }
    if (!ReadStringProp(cx, entry, "f", &flagsStr)) {
      return false;
    }
    MemberSpec m;
    m.iface = iface;
    m.name = name;
    m.kind = kind;
    m.attrs = FlagsToAttrs(flagsStr, kind == 'a');
    m.fastKind = ClassifyFastMember(iface, name, kind, false);
    if (kind == 'a') {
      std::string gStr, sStr;
      if (!ReadStringProp(cx, entry, "g", &gStr) || !ReadStringProp(cx, entry, "s", &sStr)) {
        return false;
      }
      m.hasGetter = !gStr.empty();
      m.hasSetter = !sStr.empty();
      m.fnName = gStr;
      m.setterName = sStr;
      m.sourceName = name;
      if (!JS_GetProperty(cx, entry, "gl", &propVal)) {
        return false;
      }
      m.getterLen = propVal.isNumber() ? static_cast<uint8_t>(propVal.toNumber()) : 0;
      if (!JS_GetProperty(cx, entry, "sl", &propVal)) {
        return false;
      }
      m.setterLen = propVal.isUndefined() ? 1 : static_cast<uint8_t>(propVal.toNumber());
      if (promiseObj) {
        std::string pk = iface + "." + name + ":get";
        bool hasP = false;
        if (!JS_HasOwnProperty(cx, promiseObj, pk.c_str(), &hasP)) {
          return false;
        }
        m.isPromise = hasP;
      }
    } else if (kind == 'm') {
      std::string fnStr;
      if (!ReadStringProp(cx, entry, "fn", &fnStr)) {
        return false;
      }
      m.fnName = fnStr.empty() ? name : fnStr;
      m.sourceName = m.fnName;
      if (!JS_GetProperty(cx, entry, "l", &propVal)) {
        return false;
      }
      uint8_t arity = propVal.isNumber() ? static_cast<uint8_t>(propVal.toNumber()) : 0;
      m.methodLen = arity;
      if (!JS_GetProperty(cx, entry, "nat", &propVal)) {
        return false;
      }
      m.requiredArity = (propVal.isBoolean() && !propVal.toBoolean()) ? 0 : arity;
      if (promiseObj) {
        std::string pk = iface + "." + name;
        bool hasP = false;
        if (!JS_HasOwnProperty(cx, promiseObj, pk.c_str(), &hasP)) {
          return false;
        }
        m.isPromise = hasP;
      }
      if (overloadedObj) {
        std::string ok = iface + "." + name;
        bool hasO = false;
        if (!JS_HasOwnProperty(cx, overloadedObj, ok.c_str(), &hasO)) {
          return false;
        }
        m.isOverloaded = hasO;
      }
    } else if (kind == 'v') {
      if (!JS_GetProperty(cx, entry, "v", &propVal)) {
        return false;
      }
      if (propVal.isObject()) {
        JS::RootedObject vObj(cx, &propVal.toObject());
        std::string tStr;
        if (!ReadStringProp(cx, vObj, "t", &tStr)) {
          return false;
        }
        if (tStr == "u" || tStr == "ref" || tStr == "o") {
          m.valKind = WEBIDL_VAL_UNDEF;
        } else if (tStr == "null") {
          m.valKind = WEBIDL_VAL_NULL;
        } else if (tStr == "b") {
          JS::RootedValue bv(cx);
          if (!JS_GetProperty(cx, vObj, "v", &bv)) {
            return false;
          }
          m.valKind = WEBIDL_VAL_BOOL;
          m.valBool = JS::ToBoolean(bv);
        } else if (tStr == "n") {
          JS::RootedValue nv(cx);
          if (!JS_GetProperty(cx, vObj, "v", &nv)) {
            return false;
          }
          double d = 0;
          if (!JS::ToNumber(cx, nv, &d)) {
            return false;
          }
          m.valKind = WEBIDL_VAL_NUM;
          m.valNum = d;
        } else if (tStr == "s") {
          if (!ReadStringProp(cx, vObj, "v", &m.valStr)) {
            return false;
          }
          m.valKind = WEBIDL_VAL_STR;
        } else {
          m.valKind = WEBIDL_VAL_JS;
        }
      }
    }
    uint32_t idx = static_cast<uint32_t>(spec->members.size());
    spec->filter.add(LazyKeyFilter::hashChars(reinterpret_cast<const unsigned char*>(name.data()), name.size()));
    spec->byName.emplace(name, idx);
    spec->members.push_back(std::move(m));
  }
  RegisterProtoSpecIfAbsent(iface, std::move(spec));
  args.rval().setBoolean(true);
  return true;
}

// HostNewLazyProto 在 targetGlobal 的 Realm 中新建基于 LazyProtoClass 的接口原型对象
// 参数：(targetGlobal, parentProto, iface, dispatchArr[, ctor])
bool HostNewLazyProto(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JSObject* unwrappedTarget = js::CheckedUnwrapStatic(&args[0].toObject());
  if (!unwrappedTarget) {
    return false;
  }
  JS::RootedObject targetGlobal(cx, unwrappedTarget);
  JS::RootedObject parentProto(cx, args[1].isObject() ? &args[1].toObject() : nullptr);
  std::string iface;
  JSLinearString* ifaceLin = JS_EnsureLinearString(cx, args[2].toString());
  if (!ifaceLin || !LinearToStdString(cx, ifaceLin, &iface)) {
    return false;
  }
  const ProtoSpec* spec = FindProtoSpec(iface);
  JS::RootedValue rval(cx);
  {
    JSAutoRealm ar(cx, targetGlobal);
    if (parentProto && !JS_WrapObject(cx, &parentProto)) {
      return false;
    }
    JS::RootedValue dispVal(cx, args[3]);
    JS::RootedValue ctorVal(cx, args.get(4));
    if (!JS_WrapValue(cx, &dispVal) || !JS_WrapValue(cx, &ctorVal)) {
      return false;
    }
    JS::RootedObject proto(cx, JS_NewObjectWithGivenProto(cx, &LazyProtoClass, parentProto));
    if (!proto) {
      return false;
    }
    auto* data = new LazyProtoData{spec, nullptr};
    JS::SetReservedSlot(proto, 0, JS::PrivateValue(data));
    JS::SetReservedSlot(proto, 1, dispVal);
    JS::SetReservedSlot(proto, 2, ctorVal);
    JS::SetReservedSlot(proto, 3, JS::UndefinedValue());
    rval.setObject(*proto);
  }
  if (!JS_WrapValue(cx, &rval)) {
    return false;
  }
  args.rval().set(rval);
  return true;
}

// HostSetLazyProtoCtor 回填 LazyProtoClass 原型对象的槽 2 构造器引用
bool HostSetLazyProtoCtor(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JSObject* proto = js::CheckedUnwrapStatic(&args[0].toObject());
  if (!proto) {
    return false;
  }
  JS::RootedObject protoRoot(cx, proto);
  JS::RootedValue ctorVal(cx, args[1]);
  {
    JSAutoRealm ar(cx, protoRoot);
    if (!JS_WrapValue(cx, &ctorVal)) {
      return false;
    }
    JS::SetReservedSlot(protoRoot, 2, ctorVal);
  }
  args.rval().setUndefined();
  return true;
}

// HostMakeWebIDLGetter 在 targetGlobal 的 Realm 中新建 WebIDL getter 跳板函数
// 参数：(targetGlobal, iface, name, getterName, length, isPromise, isStatic, dispatchFn)
bool HostMakeWebIDLGetter(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JSObject* unwrappedTarget = js::CheckedUnwrapStatic(&args[0].toObject());
  if (!unwrappedTarget) {
    return false;
  }
  JS::RootedObject targetGlobal(cx, unwrappedTarget);
  std::string iface, name, gName;
  if (!ArgToStdString(cx, args[1], &iface) || !ArgToStdString(cx, args[2], &name) ||
      !ArgToStdString(cx, args[3], &gName)) {
    return false;
  }
  uint8_t length = args[4].isNumber() ? static_cast<uint8_t>(args[4].toNumber()) : 0;
  bool isPromise = JS::ToBoolean(args[5]);
  bool isStatic = JS::ToBoolean(args[6]);
  MemberSpec m;
  m.iface = iface;
  m.name = name;
  m.fnName = gName;
  m.sourceName = name;
  m.kind = 'a';
  m.hasGetter = true;
  m.getterLen = length;
  m.isPromise = isPromise;
  m.isStatic = isStatic;
  m.fastKind = ClassifyFastMember(iface, name, 'a', isStatic);
  std::string key = (isStatic ? "SG|" : "G|") + iface + "|" + name + "|" + gName + "|" + std::to_string(length) + "|" +
                    (isPromise ? "1" : "0");
  const MemberSpec* spec = InternMemberSpec(key, std::move(m));
  JS::RootedValue rval(cx);
  {
    JSAutoRealm ar(cx, targetGlobal);
    JSObject* fn = NewWebIDLFunction(cx, isStatic ? WebIDLStaticGetterTrampoline : WebIDLGetterTrampoline, length, 0,
                                     spec->fnName.c_str(), spec, args[7]);
    if (!fn) {
      return false;
    }
    rval.setObject(*fn);
  }
  if (!JS_WrapValue(cx, &rval)) {
    return false;
  }
  args.rval().set(rval);
  return true;
}

// HostMakeWebIDLSetter 在 targetGlobal 的 Realm 中新建 WebIDL setter 跳板函数
// 参数：(targetGlobal, iface, name, setterName, length, dispatchFn)
bool HostMakeWebIDLSetter(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JSObject* unwrappedTarget = js::CheckedUnwrapStatic(&args[0].toObject());
  if (!unwrappedTarget) {
    return false;
  }
  JS::RootedObject targetGlobal(cx, unwrappedTarget);
  std::string iface, name, sName;
  if (!ArgToStdString(cx, args[1], &iface) || !ArgToStdString(cx, args[2], &name) ||
      !ArgToStdString(cx, args[3], &sName)) {
    return false;
  }
  uint8_t length = args[4].isUndefined() ? 1 : static_cast<uint8_t>(args[4].toNumber());
  MemberSpec m;
  m.iface = iface;
  m.name = name;
  m.setterName = sName;
  m.sourceName = name;
  m.kind = 'a';
  m.hasSetter = true;
  m.setterLen = length;
  m.fastKind = ClassifyFastMember(iface, name, 'a', false);
  std::string key = "S|" + iface + "|" + name + "|" + sName + "|" + std::to_string(length);
  const MemberSpec* spec = InternMemberSpec(key, std::move(m));
  JS::RootedValue rval(cx);
  {
    JSAutoRealm ar(cx, targetGlobal);
    JSObject* fn = NewWebIDLFunction(cx, WebIDLSetterTrampoline, length, 0, spec->setterName.c_str(), spec, args[5]);
    if (!fn) {
      return false;
    }
    rval.setObject(*fn);
  }
  if (!JS_WrapValue(cx, &rval)) {
    return false;
  }
  args.rval().set(rval);
  return true;
}

// HostMakeWebIDLMethod 在 targetGlobal 的 Realm 中新建 WebIDL 方法跳板函数
// 参数：(targetGlobal, iface, name, fnName, length, requiredArity,
//        isPromise, isOverloaded, isStatic, dispatchFn)
bool HostMakeWebIDLMethod(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JSObject* unwrappedTarget = js::CheckedUnwrapStatic(&args[0].toObject());
  if (!unwrappedTarget) {
    return false;
  }
  JS::RootedObject targetGlobal(cx, unwrappedTarget);
  std::string iface, name, fnName;
  if (!ArgToStdString(cx, args[1], &iface) || !ArgToStdString(cx, args[2], &name) ||
      !ArgToStdString(cx, args[3], &fnName)) {
    return false;
  }
  uint8_t length = args[4].isNumber() ? static_cast<uint8_t>(args[4].toNumber()) : 0;
  uint8_t required = args[5].isNumber() ? static_cast<uint8_t>(args[5].toNumber()) : 0;
  bool isPromise = JS::ToBoolean(args[6]);
  bool isOverloaded = JS::ToBoolean(args[7]);
  bool isStatic = JS::ToBoolean(args[8]);
  MemberSpec m;
  m.iface = iface;
  m.name = name;
  m.fnName = fnName;
  m.sourceName = fnName;
  m.kind = 'm';
  m.methodLen = length;
  m.requiredArity = required;
  m.isPromise = isPromise;
  m.isOverloaded = isOverloaded;
  m.isStatic = isStatic;
  m.fastKind = ClassifyFastMember(iface, name, 'm', isStatic);
  std::string key = (isStatic ? "SM|" : "M|") + iface + "|" + name + "|" + fnName + "|" + std::to_string(length) +
                    "|" + std::to_string(required) + "|" + (isPromise ? "1" : "0") + (isOverloaded ? "1" : "0");
  const MemberSpec* spec = InternMemberSpec(key, std::move(m));
  JS::RootedValue rval(cx);
  {
    JSAutoRealm ar(cx, targetGlobal);
    JSObject* fn = NewWebIDLFunction(cx, isStatic ? WebIDLStaticMethodTrampoline : WebIDLMethodTrampoline, length, 0,
                                     spec->fnName.c_str(), spec, args[9]);
    if (!fn) {
      return false;
    }
    rval.setObject(*fn);
  }
  if (!JS_WrapValue(cx, &rval)) {
    return false;
  }
  args.rval().set(rval);
  return true;
}

// HostMakeWebIDLCtor 在 targetGlobal 的 Realm 中新建 WebIDL 构造器跳板函数
// 参数：(targetGlobal, name, length, proto, protoWritable,
//        callBehavior, constructBehavior, dispatchFn)
bool HostMakeWebIDLCtor(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JSObject* unwrappedTarget = js::CheckedUnwrapStatic(&args[0].toObject());
  if (!unwrappedTarget) {
    return false;
  }
  JS::RootedObject targetGlobal(cx, unwrappedTarget);
  std::string name, callBeh, constructBeh;
  if (!ArgToStdString(cx, args[1], &name) || !ArgToStdString(cx, args[5], &callBeh) ||
      !ArgToStdString(cx, args[6], &constructBeh)) {
    return false;
  }
  uint8_t length = args[2].isNumber() ? static_cast<uint8_t>(args[2].toNumber()) : 0;
  bool protoWritable = JS::ToBoolean(args[4]);
  const CtorSpec* spec = InternCtorSpec(name, callBeh, constructBeh);
  JS::RootedValue rval(cx);
  {
    JSAutoRealm ar(cx, targetGlobal);
    JS::RootedObject ctor(cx, NewWebIDLFunction(cx, WebIDLCtorTrampoline, length, JSFUN_CONSTRUCTOR, spec->name.c_str(),
                                                spec, args[7]));
    if (!ctor) {
      return false;
    }
    // 先解析 length 与 name，使 OwnPropertyNames 保持 [length, name, prototype, ...statics] 顺序
    JS::RootedValue tmp(cx);
    if (!JS_GetProperty(cx, ctor, "length", &tmp) || !JS_GetProperty(cx, ctor, "name", &tmp)) {
      return false;
    }
    unsigned pattrs = JSPROP_PERMANENT | (protoWritable ? 0 : JSPROP_READONLY);
    JS::RootedValue protoVal(cx, args[3]);
    if (!JS_WrapValue(cx, &protoVal) || !JS_DefineProperty(cx, ctor, "prototype", protoVal, pattrs)) {
      return false;
    }
    rval.setObject(*ctor);
  }
  if (!JS_WrapValue(cx, &rval)) {
    return false;
  }
  args.rval().set(rval);
  return true;
}

// HostMakeRealmFn 在 targetGlobal 的 Realm 中新建 C++ 跳板函数，槽 0 存 implFn、槽 1 存 sourceName
// 参数：(targetGlobal, name, nargs, sourceName, implFn)
bool HostMakeRealmFn(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JSObject* unwrappedTarget = js::CheckedUnwrapStatic(&args[0].toObject());
  if (!unwrappedTarget) {
    return false;
  }
  JS::RootedObject targetGlobal(cx, unwrappedTarget);
  std::string name, srcName;
  if (!ArgToStdString(cx, args[1], &name)) {
    return false;
  }
  if (args[3].isString() && !ArgToStdString(cx, args[3], &srcName)) {
    return false;
  }
  unsigned nargs = args[2].isNumber() ? static_cast<unsigned>(args[2].toNumber()) : 0;
  JS::RootedValue rval(cx);
  {
    JSAutoRealm ar(cx, targetGlobal);
    JS::RootedValue implVal(cx, args[4]);
    if (!JS_WrapValue(cx, &implVal)) {
      return false;
    }
    JS::RootedString srcStr(cx, JS_NewStringCopyUTF8N(cx, JS::UTF8Chars(srcName.data(), srcName.size())));
    if (!srcStr) {
      return false;
    }
    JSFunction* fn = js::NewFunctionWithReserved(cx, RealmFnTrampoline, nargs, 0, name.c_str());
    if (!fn) {
      return false;
    }
    JS::RootedObject obj(cx, JS_GetFunctionObject(fn));
    js::SetFunctionNativeReserved(obj, 0, implVal);
    js::SetFunctionNativeReserved(obj, 1, JS::StringValue(srcStr));
    rval.setObject(*obj);
  }
  if (!JS_WrapValue(cx, &rval)) {
    return false;
  }
  args.rval().set(rval);
  return true;
}

// HostWebIDLSource 返回 C++ 跳板与 Realm 原生函数的 "[native code]" 源码文本，其余值返回 undefined
bool HostWebIDLSource(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  if (args.length() < 1 || !args[0].isObject()) {
    args.rval().setUndefined();
    return true;
  }
  JSObject* obj = js::CheckedUnwrapStatic(&args[0].toObject());
  if (!obj) {
    args.rval().setUndefined();
    return true;
  }
  const char* src = nullptr;
  size_t srcLen = 0;
  std::string realmSrc;
  if (JS_IsNativeFunction(obj, WebIDLGetterTrampoline) || JS_IsNativeFunction(obj, WebIDLSetterTrampoline) ||
      JS_IsNativeFunction(obj, WebIDLMethodTrampoline) || JS_IsNativeFunction(obj, WebIDLStaticGetterTrampoline) ||
      JS_IsNativeFunction(obj, WebIDLStaticMethodTrampoline)) {
    auto* spec = static_cast<const MemberSpec*>(js::GetFunctionNativeReserved(obj, 0).toPrivate());
    src = spec->sourceName.data();
    srcLen = spec->sourceName.size();
  } else if (JS_IsNativeFunction(obj, WebIDLCtorTrampoline)) {
    auto* spec = static_cast<const CtorSpec*>(js::GetFunctionNativeReserved(obj, 0).toPrivate());
    src = spec->name.data();
    srcLen = spec->name.size();
  } else if (JS_IsNativeFunction(obj, RealmFnTrampoline)) {
    JS::Value slot = js::GetFunctionNativeReserved(obj, 1);
    if (slot.isString()) {
      JSLinearString* lin = JS_EnsureLinearString(cx, slot.toString());
      if (!lin || !LinearToStdString(cx, lin, &realmSrc)) {
        return false;
      }
      src = realmSrc.data();
      srcLen = realmSrc.size();
    }
  }
  if (!src) {
    args.rval().setUndefined();
    return true;
  }
  std::string out;
  out.reserve(srcLen + 30);
  out.append("function ");
  out.append(src, srcLen);
  out.append("() {\n    [native code]\n}");
  JSString* str = JS_NewStringCopyUTF8N(cx, JS::UTF8Chars(out.data(), out.size()));
  if (!str) {
    return false;
  }
  args.rval().setString(str);
  return true;
}
