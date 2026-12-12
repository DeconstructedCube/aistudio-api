package waa

import (
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"strings"
	"sync"
	"time"

	"github.com/Mag1cFall/AIStudio2API/internal/waa/mozjs"
	"github.com/Mag1cFall/AIStudio2API/internal/waa/prooftime"
	"github.com/Mag1cFall/AIStudio2API/internal/waa/rhythm"
)

// Options 定义一份 BotGuard VM 的解释器、宿主现场与网络依赖
type Options struct {
	Challenge   Challenge
	Interpreter string
	Profile     Profile
	LoadImage   func(string) bool
	// LoadFrame 以浏览器 iframe 导航形状载入地址，返回是否收到文档响应
	LoadFrame func(string) bool
	// Pointer 是页面上可信指针与焦点所在的位置，同一页面先后新建的 VM 共用；为 nil 时按刚载入的页面
	Pointer *Pointer
	// Rhythm 是账户点击与粘贴的事件节奏
	Rhythm rhythm.Rhythm
	// Start 是页面 load 事件结束的时刻，晚于现在时真实等到这一时刻再新建 VM，见 aistudio/waa/waa.md「不变量」
	Start time.Time
}

// Pointer 记录页面上可信指针与焦点所在位置，由同一页面先后新建的 VM 共用
// 所有状态由内部 mu 保护，可跨 goroutine 安全访问；状态迁移见 aistudio/waa/waa.md「5. 提示词、事件与受保护请求 / 事件语义」
type Pointer struct {
	mu sync.Mutex
	// at 是指针所在位置，未进入页面时为空
	// 取值含 prompt/run/turn/rerun/content/answer/result/submit、newchat/backdrop/discard/category 及运行设置各控件
	at string
	// focus 是焦点所在位置（含 prompt/run/rerun/result/submit、newchat/dialog 及运行设置各控件），不在页面元素上时为空
	focus string
	// rounds 是最近一次 Rerun 或提交函数结果时的对话轮数，决定最后一轮、Rerun 按钮与函数结果表单的纵向位置
	rounds int
	// edited 表示焦点进入输入框（prompt、result、instructions、declarations）后粘贴过内容，焦点移出时由 Firefox 派发 change
	edited bool
	// clicked 是最近一次派发可信 click 的时刻
	clicked time.Time
	// streamed 是流式回答中最近一次派发指针下元素变化事件的时刻
	streamed time.Time
}

// Clicked 返回最近一次派发可信 click 的时刻
func (pointer *Pointer) Clicked() time.Time {
	pointer.mu.Lock()
	defer pointer.mu.Unlock()
	return pointer.clicked
}

// NewPointer 返回刚载入的页面上的位置：指针还没进入页面，焦点在提示词输入框
func NewPointer() *Pointer {
	return &Pointer{focus: "prompt"}
}

// Runtime 在共享 SpiderMonkey 分片中持有一份与官网页面同形态的 BotGuard VM 生命周期
// 并发约束：
//   - operationMu 串行化同一 VM 的取 proof 与 RefreshSnapshot，锁序位于 pointer.mu 与 waaShard.mu 之前
//   - results、nextResult、metrics 与句柄的使用和释放仅在所属分片线程；Close 可在调用方读 shutdown 与 agent.cx 以投递关闭和定向中断
//   - 对外公开方法均可跨 goroutine 调用，经 eventLoop 投递至分片线程串行执行
type Runtime struct {
	loop       *eventLoop
	agent      *agent
	snapshot   mozjs.Handle
	shutdown   mozjs.Handle
	prompt     mozjs.Handle
	mouse      mozjs.Handle
	key        mozjs.Handle
	clear      mozjs.Handle
	setStorage mozjs.Handle
	runSnap    mozjs.Handle
	deliver    mozjs.Handle
	results    map[float64]func(string)
	nextResult float64
	// metrics 是上次取出以来按官网包装层记录的 BotGuard 指标，只在事件循环中读写
	metrics []BotGuardMetric
	// operationMu 串行化同一 VM 上的取 proof 与刷新 snapshot 操作
	operationMu sync.Mutex
	pointer     *Pointer
	rhythm      rhythm.Rhythm
	closeOnce   sync.Once
}

// idleGCDelay 为整条分片空闲后执行普通 GC（保留 JIT）的等待时长，见 aistudio/waa/waa.md「6. 生命周期、运行数据与失败处理 / VM 生命周期」
const idleGCDelay = 5 * time.Minute

// longIdleGCDelay 为整条分片长时间无请求后执行收缩 GC 回收 JIT 代码与空闲内存的等待时长
var longIdleGCDelay = 30 * time.Minute

// pageControlsFactoryScript 在分片内仅编译一次，为每个顶层 Realm 生成提示词、鼠标、键盘、清空与 localStorage 操作函数
// 元素布局与事件目标见 aistudio/waa/waa.md「5. 提示词、事件与受保护请求 / 事件语义」
//
//go:embed page_controls.js
var pageControlsFactoryScript string

// pointerScript 供测试直接调用页面鼠标布局计算函数
var pointerScript = `(` + pageControlsFactoryScript + `)(globalThis).mouse`

// pointerStep 是一次可信指针操作与它之前的间隔
// move 把指针移到 to，press 按下并把焦点移到指针下的按钮，release 抬起并点击
// replace 为页面替换了指针下的元素，stream 为流式回答使指针下的元素在对话区与回答段落之间变化
// focus 与 refocus 为页面把焦点移到 to，refocus 时原焦点所在元素已移除
// cover 为 to 处的遮罩盖住指针下的元素，uncover 为遮罩移除后指针下为 to
type pointerStep struct {
	delay  time.Duration
	action string
	to     string
}

// streamFrame 是 Firefox 在内容移动后为静止指针补发离开与进入事件的最小间隔，即 60 Hz 下的一帧
const streamFrame = 16 * time.Millisecond

// click 返回以可信指针移到 to、按账户节奏的单次采样按下再抬起的各步
func (runtime *Runtime) click(to string) []pointerStep {
	step := runtime.rhythm.Sample()
	return []pointerStep{{0, "move", to}, {rhythm.Duration(step.Press), "press", ""}, {rhythm.Duration(step.Hold), "release", ""}}
}

// rerunClick 返回把指针移到最后一轮中心、等 Rerun 按钮出现后以同样方式点击它的各步
func (runtime *Runtime) rerunClick() []pointerStep {
	step := runtime.rhythm.Sample()
	steps := runtime.click("rerun")
	steps[0].delay = rhythm.Duration(step.RerunHover)
	return append([]pointerStep{{0, "move", "turn"}}, steps...)
}

// keyStep 是一组可信键盘与输入事件与它之前的间隔
type keyStep struct {
	delay time.Duration
	types []string
}

// pasteKeys 返回按账户节奏的单次采样在官网输入框按 Ctrl+V 粘贴的各组事件：按下 Control、按下 V 并粘贴、抬起 V、抬起 Control
// 事件序列见 aistudio/waa/waa.md「5. 提示词、事件与受保护请求 / 事件语义」
func (runtime *Runtime) pasteKeys() []keyStep {
	step := runtime.rhythm.Sample()
	return []keyStep{
		{rhythm.Duration(step.PasteLead), []string{"keydown:Control"}},
		{rhythm.Duration(step.Control), []string{"keydown:v", "paste", "beforeinput", "input"}},
		{rhythm.Duration(step.Key), []string{"keyup:v"}},
		{rhythm.Duration(step.Release), []string{"keyup:Control"}},
	}
}

// events 返回 step 在当前位置上 Firefox 依次派发的事件与事件涉及的位置，并把位置更新为操作之后
// 按下时焦点移到指针下的元素，确认框的 Discard and continue 按钮不取得焦点
// Run 按钮切换为 Stop 或切换回 Run 时指针下为新按钮
// Rerun 后最后一轮被移除时指针下为对话区，焦点随按钮移除而不在页面元素上，不派发 focusout
// 事件转移规则见 aistudio/waa/waa.md「5. 提示词、事件与受保护请求 / 事件语义」
func (pointer *Pointer) events(step pointerStep, at time.Time) (from, to, blurred, focused string, rounds int, types []string) {
	pointer.mu.Lock()
	defer pointer.mu.Unlock()
	from, to, blurred, focused, rounds = pointer.at, pointer.at, pointer.focus, pointer.focus, pointer.rounds
	switch step.action {
	case "move":
		to = step.to
		switch from {
		case to:
			types = []string{"pointermove", "mousemove"}
		case "":
			types = []string{"pointerover", "pointermove", "mouseover", "mousemove"}
		default:
			types = []string{"pointerout", "pointerover", "pointermove", "mouseout", "mouseover", "mousemove"}
		}
	case "press":
		types = []string{"pointerdown", "mousedown"}
		if from == "discard" {
			break
		}
		if focused = from; focused != blurred {
			if (blurred == "prompt" || blurred == "result" || blurred == "instructions" || blurred == "declarations") && pointer.edited {
				types = append(types, "change")
				pointer.edited = false
			}
			if blurred != "" {
				types = append(types, "focusout")
			}
			types = append(types, "focusin")
		}
	case "release":
		types = []string{"pointerup", "mouseup", "click"}
		pointer.clicked = at
	case "replace":
		switch from {
		case "run":
		case "rerun":
			to = "content"
			if focused == "rerun" {
				focused = ""
			}
		case "submit":
			to = "content"
		default:
			return
		}
		from = ""
		types = []string{"pointerover", "mouseover"}
	case "stream":
		switch from {
		case "content":
			to = "answer"
		case "answer":
			to = "content"
		default:
			return
		}
		if at.Sub(pointer.streamed) < streamFrame {
			return
		}
		pointer.streamed = at
		types = []string{"pointerout", "pointerover", "mouseout", "mouseover"}
	case "focus":
		focused = step.to
		types = []string{"focusout", "focusin"}
	case "refocus":
		focused = step.to
		types = []string{"focusin"}
	case "cover":
		to = step.to
		types = []string{"pointerout", "pointerover", "mouseout", "mouseover"}
	case "uncover":
		to = step.to
		from = ""
		types = []string{"pointerover", "mouseover"}
	}
	pointer.at, pointer.focus = to, focused
	return
}

// runSnapScript 在各账户自己的顶层 Realm 中求值，使 snapshot 回调与 4 元素稠密选项数组均归属账户顶层 Realm
// 调用约定见 aistudio/waa/waa.md「5. 提示词、事件与受保护请求 / snapshot、proof 与发送」
//
//go:embed run_snap.js
var runSnapScript string

// recorderScript 在各账户自己的顶层 Realm 中求值，返回传给初始化函数的计时回调与四个记录函数数组
//
//go:embed recorder.js
var recorderScript string

// BotGuardMetric 是官网 BotGuard 包装层记录的一条 client streamz 指标
// Metric 为 ec 或 cec 时 Value 是计数增量，其余为分布取值
type BotGuardMetric struct {
	Metric string
	Label  string
	Value  float64
}

// NewRuntime 在 Firefox 宿主中加载解释器并初始化 challenge program
// 若 Options.Start 晚于当前时刻则真实等待至该时刻；ctx 取消或初始化失败时自动释放分片登记
func NewRuntime(ctx context.Context, options Options) (*Runtime, error) {
	return newRuntime(ctx, options, "")
}

// newRuntime 创建 VM，prelude 在顶层宿主安装后、解释器执行前运行
// 就绪后经宿主维护任务预热热接口，并执行保留 JIT 的普通 GC 回收初始化残留
func newRuntime(ctx context.Context, options Options, prelude string) (*Runtime, error) {
	if options.Interpreter == "" {
		return nil, errors.New("WAA 解释器为空")
	}
	if options.Challenge.Program == "" || options.Challenge.GlobalName == "" {
		return nil, errors.New("WAA challenge 缺少 program")
	}
	sourceName := options.Challenge.InterpreterURL
	if sourceName == "" {
		sourceName = "https://www.google.com/js/bg/" + options.Challenge.InterpreterHash + ".js"
	}
	zone := options.Profile.TimeZone
	if zone == "" {
		zone = "UTC"
	}
	location, err := time.LoadLocation(zone)
	if err != nil {
		return nil, err
	}
	if wait := time.Until(options.Start); wait > 0 {
		timer := time.NewTimer(wait)
		select {
		case <-timer.C:
		case <-ctx.Done():
			timer.Stop()
			return nil, ctx.Err()
		}
	}
	shard, loop, err := defaultShardPool.acquire()
	if err != nil {
		return nil, err
	}
	pointer := options.Pointer
	if pointer == nil {
		pointer = NewPointer()
	}
	runtime := &Runtime{loop: loop, results: make(map[float64]func(string)), pointer: pointer, rhythm: options.Rhythm}
	ready := make(chan error, 1)
	var readyOnce sync.Once
	complete := func(err error) { readyOnce.Do(func() { ready <- err }) }
	if !loop.post(func() {
		state := &agent{
			shard:           shard,
			cx:              shard.cx,
			loop:            loop,
			profile:         options.Profile,
			loadImage:       options.LoadImage,
			loadFrame:       options.LoadFrame,
			timezone:        location.String(),
			locale:          options.Profile.Locale,
			navigationStart: options.Profile.NavigationStart,
		}
		runtime.agent = state
		loop.activate = state.activateVM
		loop.afterTask = state.afterTask
		loop.cleanup = runtime.cleanupOnThread
		state.activateVM()
		if err := runtime.start(options, sourceName, prelude, complete); err != nil {
			complete(err)
		}
	}) {
		loop.close()
		<-loop.exited
		return nil, errors.New("WAA 事件循环未启动")
	}
	select {
	case err := <-ready:
		if err != nil {
			loop.close()
			<-loop.exited
			return nil, err
		}
		// 启动就绪后经宿主维护任务预热请求路径热接口，再执行保留 JIT 的普通 GC，见 aistudio/waa/waa.md「4. Firefox 宿主与键顺序」
		loop.postHost(func() {
			if runtime.agent.warm != 0 {
				warm := runtime.agent.warm
				runtime.agent.warm = 0
				if value, err := runtime.agent.cx.Call(warm, 0); err == nil {
					runtime.agent.cx.ReleaseValue(value)
				} else {
					runtime.agent.release(err)
				}
				runtime.agent.cx.Release(warm)
			}
			shard.gcIfDue()
		})
		return runtime, nil
	case <-ctx.Done():
		loop.close()
		<-loop.exited
		return nil, ctx.Err()
	}
}

// start 仅在分片线程调用，安装顶层 Realm、执行解释器并调用 BotGuard 初始化函数，snapshot 就绪时调用 complete
// 参数顺序见 aistudio/waa/waa.md「3. 解释器、VM 与 Realm / 初始化调用」
func (runtime *Runtime) start(options Options, sourceName, prelude string, complete func(error)) error {
	state := runtime.agent
	cx := state.cx
	shard := state.shard
	top, err := state.installRealm("top", shard.anchor)
	if err != nil {
		return err
	}
	state.top = top
	if runtime.runSnap, err = handleOf(state.evaluate(top.global, runSnapScript, hostScriptName)); err != nil {
		return fmt.Errorf("编译 WAA 宿主辅助函数: %w", err)
	}
	controls, err := handleOf(state.invoke(shard.controlsFactory, 0, mozjs.Object(top.global)))
	if err != nil {
		return fmt.Errorf("编译 WAA 页面操作脚本: %w", err)
	}
	defer cx.Release(controls)
	if runtime.prompt, err = handleOf(cx.Get(controls, "prompt")); err != nil {
		return err
	}
	if runtime.mouse, err = handleOf(cx.Get(controls, "mouse")); err != nil {
		return err
	}
	if runtime.key, err = handleOf(cx.Get(controls, "key")); err != nil {
		return err
	}
	if runtime.clear, err = handleOf(cx.Get(controls, "clear")); err != nil {
		return err
	}
	if runtime.setStorage, err = handleOf(cx.Get(controls, "setStorage")); err != nil {
		return err
	}
	if prelude != "" {
		value, err := state.evaluate(top.global, prelude, "")
		if err != nil {
			return fmt.Errorf("执行 prelude: %w", err)
		}
		cx.ReleaseValue(value)
	}
	value, err := state.evaluate(top.global, options.Interpreter, sourceName)
	if err != nil {
		return fmt.Errorf("执行 WAA 解释器: %w", err)
	}
	cx.ReleaseValue(value)
	object, err := handleOf(cx.Get(top.global, options.Challenge.GlobalName))
	if err != nil {
		return errors.New("WAA 解释器未定义全局对象")
	}
	defer cx.Release(object)
	initialize, err := handleOf(cx.Get(object, "a"))
	if err != nil {
		return errors.New("WAA 解释器缺少初始化函数")
	}
	defer cx.Release(initialize)
	signals, state0, err := experimentSignals(cx, top.global, options.Challenge.ClientExperimentsStateBlob)
	if err != nil {
		return err
	}
	defer cx.ReleaseValue(signals)
	initStarted := runtime.loop.now()
	runtime.metrics = append(runtime.metrics, BotGuardMetric{Metric: "ec", Label: "t", Value: 1})
	callback, cbSlot, err := cx.NewFunctionTracked(top.global, "", 2, func(call *mozjs.Call) error {
		snapshot := call.Arg(0)
		if snapshot.Kind != mozjs.KindHandle {
			complete(errors.New("WAA 解释器未返回 snapshot 函数"))
			return nil
		}
		runtime.metrics = append(runtime.metrics, BotGuardMetric{Metric: "el", Label: "t", Value: math.Floor(runtime.loop.now() - initStarted)})
		runtime.snapshot = snapshot.Handle
		if shutdown := call.Arg(1); shutdown.Kind == mozjs.KindHandle {
			runtime.shutdown = shutdown.Handle
		}
		complete(nil)
		return nil
	})
	if err != nil {
		return err
	}
	state.nativeIDs = append(state.nativeIDs, cbSlot)
	defer cx.Release(callback)
	if runtime.deliver, err = runtime.newDeliver(); err != nil {
		return err
	}
	record, recSlot, err := cx.NewFunctionTracked(top.global, "", 3, func(call *mozjs.Call) error {
		label := call.Arg(1)
		cx.ReleaseValue(label)
		text := label.String
		if label.Kind == mozjs.KindNumber {
			text = fmt.Sprint(label.Number)
		}
		runtime.metrics = append(runtime.metrics, BotGuardMetric{Metric: call.ArgString(0), Label: text, Value: call.ArgNumber(2)})
		return nil
	})
	if err != nil {
		return err
	}
	state.nativeIDs = append(state.nativeIDs, recSlot)
	defer cx.Release(record)
	recorder, err := handleOf(state.evaluate(top.global, recorderScript, ""))
	if err != nil {
		return fmt.Errorf("编译 WAA 宿主辅助函数: %w", err)
	}
	defer cx.Release(recorder)
	recorded, err := handleOf(state.invoke(recorder, 0, mozjs.Object(record)))
	if err != nil {
		return err
	}
	defer cx.Release(recorded)
	eventCb, err := cx.Get(recorded, "0")
	if err != nil {
		return err
	}
	defer cx.ReleaseValue(eventCb)
	loggers, err := cx.Get(recorded, "1")
	if err != nil {
		return err
	}
	defer cx.ReleaseValue(loggers)
	result, err := state.invoke(initialize, object, mozjs.String(options.Challenge.Program), mozjs.Object(callback), mozjs.Bool(true), mozjs.Undefined(), eventCb, signals, state0, mozjs.Bool(false), loggers)
	if err != nil {
		return fmt.Errorf("初始化 WAA program: %w", err)
	}
	cx.ReleaseValue(result)
	return nil
}

// newDeliver 新建把 (序号, 结果) 交给等待中的请求的原生函数，仅处理异步完成的 snapshot 回调
func (runtime *Runtime) newDeliver() (mozjs.Handle, error) {
	state := runtime.agent
	deliver, slot, err := state.cx.NewFunctionTracked(state.top.global, "deliver", 2, func(call *mozjs.Call) error {
		id := call.ArgNumber(0)
		value := call.Arg(1)
		state.cx.ReleaseValue(value)
		text := value.String
		if value.Kind != mozjs.KindString {
			text = fmt.Sprint(value.Number)
		}
		if finish, ok := runtime.results[id]; ok {
			delete(runtime.results, id)
			finish(text)
		}
		return nil
	})
	if err != nil {
		return 0, err
	}
	state.nativeIDs = append(state.nativeIDs, slot)
	return deliver, nil
}

// experimentSignals 按官网规则从 client experiments blob 派生 signal lists 与持久状态
// 派生规则见 aistudio/waa/waa.md「2. SpiderMonkey bootstrap 与网络输入 / client experiments」
func experimentSignals(cx *mozjs.Context, global mozjs.Handle, blob string) (mozjs.Value, mozjs.Value, error) {
	state := mozjs.Undefined()
	if blob == "" {
		signals, err := cx.ParseJSON(global, "[[],[]]")
		return signals, state, err
	}
	var fields []json.RawMessage
	if err := json.Unmarshal([]byte(blob), &fields); err != nil {
		return mozjs.Value{}, state, fmt.Errorf("解析 client experiments blob: %w", err)
	}
	var low, high []float64
	// 槽位 5 为 [value, key] 列表：按官网 BotGuard 规则以 key <= 53 分成第一组与第二组
	if len(fields) > 5 {
		var entries [][]json.RawMessage
		_ = json.Unmarshal(fields[5], &entries)
		for _, entry := range entries {
			if len(entry) < 2 {
				continue
			}
			var value, key float64
			if json.Unmarshal(entry[0], &value) != nil || json.Unmarshal(entry[1], &key) != nil {
				continue
			}
			if key <= 53 {
				low = append(low, value)
			} else {
				high = append(high, value)
			}
		}
	}
	// 槽位 4 为非空字符串时作为持久状态传给初始化函数，否则保持 undefined
	if len(fields) > 4 {
		var stored string
		if json.Unmarshal(fields[4], &stored) == nil && stored != "" {
			state = mozjs.String(stored)
		}
	}
	// 两组按序展平为 [list, types]：第一组（key <= 53）类型码为 1，第二组为 2
	list := make([]float64, 0, len(low)+len(high))
	types := make([]int, 0, len(low)+len(high))
	for _, value := range low {
		list = append(list, value)
		types = append(types, 1)
	}
	for _, value := range high {
		list = append(list, value)
		types = append(types, 2)
	}
	encoded, err := json.Marshal([]any{list, types})
	if err != nil {
		return mozjs.Value{}, state, err
	}
	signals, err := cx.ParseJSON(global, string(encoded))
	return signals, state, err
}

// Settle 等待 VM 发出的页面资源请求完成，请求完成回调中发出的新请求一并等待
func (runtime *Runtime) Settle(ctx context.Context) error {
	done := make(chan struct{})
	if !runtime.loop.post(func() {
		if runtime.agent.pending == 0 {
			close(done)
			return
		}
		runtime.agent.settled = append(runtime.agent.settled, done)
	}) {
		return errors.New("WAA runtime 已关闭")
	}
	select {
	case <-done:
		return nil
	case <-runtime.loop.done:
		return errors.New("WAA runtime 已关闭")
	case <-ctx.Done():
		return ctx.Err()
	}
}

// action 是一次界面操作中的单步动作
type action struct {
	// after 是与上一步的 VM 时钟间隔
	after time.Duration
	// run 在事件循环线程中执行本步
	run func() error
	// runTimed 非空时在单次 cgo 中完成设表、调用与收尾，返回结束 VM 时钟与错误
	runTimed func(started, pace, limit float64) (float64, error)
	// span 与 pace 含义见 timedJob
	span float64
	pace float64
	// holds 与 frees 记录本步按下与抬起的指针或按键标识，用于中途出错或取消时成对释放
	holds string
	frees string
}

// perform 把 actions 按间隔排进 VM 此前的空闲区间并等待执行完成，空闲不足时仅真实等待差额
// 任一步出错或 ctx 取消时立即抬起已按下的指针与按键，后续步骤不再执行且不推进 VM 时钟
func (runtime *Runtime) perform(ctx context.Context, actions []action) error {
	return runtime.performFitted(ctx, func(float64) []action { return actions })
}

// performFitted 与 perform 相同，各步由 build 在事件循环中按此前空闲的 VM 时钟毫秒数给出
// ctx 取消时立即返回 ctx.Err()，并在取消时刻投递任务抬起已按下的指针与按键
func (runtime *Runtime) performFitted(ctx context.Context, build func(idle float64) []action) error {
	result := make(chan error, 1)
	failed := false
	var actions []action
	done := 0
	// release 返回其余各步中抬起已按下、还没有抬起的指针与按键的各步，只在事件循环中调用
	release := func() []action {
		held := map[string]bool{}
		for _, item := range actions[:done] {
			if item.holds != "" {
				held[item.holds] = true
			}
			delete(held, item.frees)
		}
		var pending []action
		for _, item := range actions[done:] {
			if held[item.frees] {
				delete(held, item.frees)
				pending = append(pending, item)
			}
		}
		return pending
	}
	// stop 在事件循环中停止其余各步，并依次执行 release 给出的各步
	stop := func() error {
		failed = true
		var errs []error
		for _, item := range release() {
			errs = append(errs, item.run())
		}
		if err := errors.Join(errs...); err != nil {
			return fmt.Errorf("抬起按下的指针与按键: %w", err)
		}
		return nil
	}
	if !runtime.loop.arrange(func(idle float64) []timedJob {
		actions = build(idle)
		jobs := make([]timedJob, len(actions))
		for index, item := range actions {
			if item.runTimed != nil {
				jobs[index] = timedJob{after: item.after, span: item.span, pace: item.pace, halt: &failed, customRun: func(started, pace, limit float64) float64 {
					if err := ctx.Err(); err != nil {
						mozjs.SetClock(started, pace, limit)
						stopErr := stop()
						runtime.agent.afterTask()
						clockEnd := mozjs.Clock()
						result <- errors.Join(err, stopErr)
						return clockEnd
					}
					clockEnd, err := item.runTimed(started, pace, limit)
					done = index + 1
					if err != nil {
						stopErr := stop()
						runtime.agent.afterTask()
						clockEnd = mozjs.Clock()
						result <- errors.Join(err, stopErr)
						return clockEnd
					}
					if index == len(actions)-1 {
						result <- nil
					}
					return clockEnd
				}}
			} else {
				jobs[index] = timedJob{after: item.after, span: item.span, pace: item.pace, halt: &failed, job: func() {
					if err := ctx.Err(); err != nil {
						result <- errors.Join(err, stop())
						return
					}
					err := item.run()
					done = index + 1
					if err != nil {
						result <- errors.Join(err, stop())
						return
					}
					if index == len(actions)-1 {
						result <- nil
					}
				}}
			}
		}
		return jobs
	}) {
		return errors.New("WAA runtime 已关闭")
	}
	select {
	case err := <-result:
		return err
	case <-runtime.loop.done:
		return errors.New("WAA runtime 已关闭")
	case <-ctx.Done():
		// 停止其余各步与抬起按下的指针与按键都排在取消时刻，此后排进事件循环的操作都在它们之后
		at := mozjs.Now()
		runtime.loop.push(&task{at: at, host: true, job: func() {
			if failed || done == len(actions) || len(release()) == 0 {
				failed = true
				return
			}
			runtime.loop.push(&task{at: at, job: func() {
				if failed {
					return
				}
				if err := stop(); err != nil {
					slog.Warn("取消界面操作后抬起按下的指针与按键失败", "error", err)
				}
			}})
		}})
		return ctx.Err()
	}
}

// actionsNeed 返回 actions 排进空闲区间所需的 VM 时钟毫秒数
func actionsNeed(actions []action) float64 {
	var total float64
	for _, item := range actions {
		total += need(item.after, item.span, item.pace)
	}
	return total
}

// fillPrompt 返回向页面提示词输入框写入文本并派发 input/change 的一步，见 aistudio/waa/waa.md「5. 提示词、事件与受保护请求 / 提示词写入」
func (runtime *Runtime) fillPrompt(prompt string) []action {
	prompt = textareaValue(prompt)
	return []action{{run: func() error {
		value, err := runtime.agent.invoke(runtime.prompt, 0, mozjs.String(prompt))
		if err != nil {
			runtime.agent.release(err)
			return fmt.Errorf("写入页面提示词: %w", err)
		}
		runtime.agent.cx.ReleaseValue(value)
		if value.Kind != mozjs.KindBool || !value.Bool {
			return errors.New("页面提示词状态未同步")
		}
		return nil
	}}}
}

// textareaValue 返回按 Firefox textarea 取值规则把 CRLF 与 CR 规范为 LF 的文本
func textareaValue(value string) string {
	return strings.ReplaceAll(strings.ReplaceAll(value, "\r\n", "\n"), "\r", "\n")
}

// Proof 同步页面提示词后为 SHA-256 digest 生成 snapshot proof，结束后清空输入框
func (runtime *Runtime) Proof(ctx context.Context, digest string, prompt string) (string, error) {
	return runtime.proof(ctx, digest, prompt, func(text string, _ float64) []action { return runtime.fillPrompt(text) }, nil)
}

// RunProof 按官网 GenerateContent 顺序粘贴提示词并点击 Run，随后为 SHA-256 digest 生成 fresh proof
// 输入框无焦点时先以可信指针点击，返回前清空输入框
func (runtime *Runtime) RunProof(ctx context.Context, digest string, prompt string) (string, error) {
	return runtime.proof(ctx, digest, prompt, func(text string, _ float64) []action { return runtime.paste(text) }, runtime.click("run"))
}

// SettingStep 是点击 Run 之前在运行设置中的一次可信指针点击
// Wait 为与上一步的间隔，Text 非空时点击后以可信键盘粘贴 Text
// To 为点击位置：selector、all、row、level、option、system、instructions、close、
// grounding、functions、edit、declarations、save
// Clicked 在抬起后以 click 事件发生时的 VM 墙上时刻调用
type SettingStep struct {
	Wait    time.Duration
	To      string
	Text    string
	Clicked func(at time.Time)
}

// RunProofAfter 做完运行设置操作后粘贴文本并点击 Run，为 SHA-256 digest 生成 fresh proof
// groups 按顺序做，放不下的一组与其后各组这次不做，步数计入 prooftime 的跳过步数
// newChat 不为 nil 且连同运行设置与粘贴都放得下时先点顶栏 New chat 并在确认框点 Discard and continue
// 放不下时这次不点 New chat，两次点击计入跳过步数；点击确认后以 click 事件发生时的 VM 墙上时刻调用 newChat
// 做过运行设置时隔 back 以可信指针点击提示词输入框；各步按 VM 时钟排进空闲区间，不足时仅真实等待差额
// 操作顺序见 aistudio/waa/waa.md「3. 解释器、VM 与 Realm / 静置与 Run」
func (runtime *Runtime) RunProofAfter(ctx context.Context, digest string, prompt string, newChat func(at time.Time), groups [][]SettingStep, back time.Duration) (string, error) {
	return runtime.proof(ctx, digest, prompt, func(text string, idle float64) []action {
		click := runtime.click("prompt")
		click[0].delay = back
		resume := append(runtime.pointerActions(click), runtime.pasteInto("prompt", text)...)
		var settings []action
		done := 0
		for ; done < len(groups); done++ {
			group := runtime.settingActions(groups[done])
			if actionsNeed(settings)+actionsNeed(group)+actionsNeed(resume) > idle {
				break
			}
			settings = append(settings, group...)
		}
		skipped := 0
		for _, group := range groups[done:] {
			skipped += len(group)
		}
		var actions []action
		if newChat != nil {
			chat := runtime.newChatActions(newChat)
			paste := runtime.pasteInto("prompt", text)
			if len(settings) > 0 {
				paste = resume
			}
			if actionsNeed(chat)+actionsNeed(settings)+actionsNeed(paste) <= idle {
				actions = chat
			} else {
				skipped += newChatClicks
			}
		}
		prooftime.Skip(ctx, skipped)
		if len(settings) == 0 {
			if len(actions) > 0 {
				return append(actions, runtime.pasteInto("prompt", text)...)
			}
			return runtime.paste(text)
		}
		return append(append(actions, settings...), resume...)
	}, runtime.click("run"))
}

// newChatClicks 是开启新对话的点击数：顶栏 New chat 与确认框的 Discard and continue
const newChatClicks = 2

// 官网点顶栏 New chat 后确认框各步的间隔
const (
	// newChatDialogFocus 是点击 New chat 到焦点移入确认框
	newChatDialogFocus = 18 * time.Millisecond
	// newChatBackdrop 是焦点移入确认框到遮罩出现在指针下
	newChatBackdrop = 860 * time.Millisecond
	// newChatDiscardMove 是遮罩出现到指针移到 Discard and continue
	newChatDiscardMove = 300 * time.Millisecond
	// newChatPromptFocus 是点击 Discard and continue 到新对话页的提示词输入框取得焦点
	newChatPromptFocus = 383 * time.Millisecond
	// newChatUncover 是提示词输入框取得焦点到确认框移除后指针下为新对话页内容
	newChatUncover = 560 * time.Millisecond
)

// afterAction 在 action 正常完成后调用 fn，同时兼容普通 run 与单次 cgo 的 runTimed 路径
func afterAction(a *action, fn func()) {
	if a.runTimed != nil {
		prev := a.runTimed
		a.runTimed = func(started, pace, limit float64) (float64, error) {
			clockEnd, err := prev(started, pace, limit)
			if err == nil {
				fn()
			}
			return clockEnd, err
		}
	}
	if a.run != nil {
		prev := a.run
		a.run = func() error {
			if err := prev(); err != nil {
				return err
			}
			fn()
			return nil
		}
	}
}

// newChatActions 返回点击 New chat 并通过确认框开启新对话的完整交互步骤
// 含焦点移入确认框、遮罩覆盖、点 Discard and continue、新对话输入框获焦与遮罩移除；确认点击后以 VM 墙上时刻调用 discarded
func (runtime *Runtime) newChatActions(discarded func(at time.Time)) []action {
	actions := runtime.pointerActions(runtime.click("newchat"))
	confirm := runtime.click("discard")
	confirm[0].delay = newChatDiscardMove
	actions = append(actions, runtime.pointerActions([]pointerStep{{newChatDialogFocus, "focus", "dialog"}, {newChatBackdrop, "cover", "backdrop"}})...)
	confirmed := runtime.pointerActions(confirm)
	afterAction(&confirmed[len(confirmed)-1], func() { discarded(runtime.pointer.Clicked()) })
	actions = append(actions, confirmed...)
	return append(actions, runtime.pointerActions([]pointerStep{{newChatPromptFocus, "refocus", "prompt"}, {newChatUncover, "uncover", "category"}})...)
}

// settingActions 返回以可信指针点击 steps 各位置、需要时以可信键盘粘贴的各步，Clicked 在抬起后调用
func (runtime *Runtime) settingActions(steps []SettingStep) []action {
	var actions []action
	for _, step := range steps {
		click := runtime.click(step.To)
		click[0].delay = step.Wait
		pointer := runtime.pointerActions(click)
		if step.Clicked != nil {
			clicked := step.Clicked
			afterAction(&pointer[len(pointer)-1], func() { clicked(runtime.pointer.Clicked()) })
		}
		actions = append(actions, pointer...)
		if step.Text != "" {
			actions = append(actions, runtime.pasteInto(step.To, step.Text)...)
		}
	}
	return actions
}

// SubmitProof 按官网提交函数结果的顺序点击函数响应输入框、粘贴 result 并提交，随后为 SHA-256 digest 生成 fresh proof
// rounds 为当前对话轮数，用于定位最后一轮函数调用块；依据见 aistudio/waa/waa.md「5. 提示词、事件与受保护请求 / 事件语义」
func (runtime *Runtime) SubmitProof(ctx context.Context, digest string, result string, rounds int) (string, error) {
	runtime.pointer.mu.Lock()
	runtime.pointer.rounds = rounds
	runtime.pointer.mu.Unlock()
	return runtime.proof(ctx, digest, result, func(text string, _ float64) []action {
		return append(runtime.pointerActions(runtime.click("result")), runtime.pasteInto("result", text)...)
	}, runtime.click("submit"))
}

// paste 返回在输入框没有焦点时以可信指针点击输入框、再按 pasteKeys 以可信键盘粘贴提示词的各步
func (runtime *Runtime) paste(prompt string) []action {
	runtime.pointer.mu.Lock()
	focused := runtime.pointer.focus == "prompt"
	runtime.pointer.mu.Unlock()
	var actions []action
	if !focused {
		actions = runtime.pointerActions(runtime.click("prompt"))
	}
	return append(actions, runtime.pasteInto("prompt", prompt)...)
}

// pasteInto 返回按 pasteKeys 以可信键盘把 text 粘贴进有焦点的 target 输入框（prompt、result 或运行设置输入框）的各步
func (runtime *Runtime) pasteInto(target string, text string) []action {
	prompt := textareaValue(text)
	keys := runtime.pasteKeys()
	actions := make([]action, len(keys))
	for index, step := range keys {
		pasted := step.types[len(step.types)-1] == "input"
		typesJoined := strings.Join(step.types, ",")
		text := ""
		if pasted {
			text = prompt
		}
		actions[index] = action{
			after: step.delay,
			run: func() error {
				same, err := runtime.keyInput(target, text, typesJoined)
				if err != nil {
					return err
				}
				if pasted {
					if !same {
						return errors.New("页面提示词状态未同步")
					}
					runtime.pointer.mu.Lock()
					runtime.pointer.edited = true
					runtime.pointer.mu.Unlock()
				}
				return nil
			},
			runTimed: func(started, pace, limit float64) (float64, error) {
				same, clockEnd, err := runtime.keyInputTimed(started, pace, limit, target, text, typesJoined)
				if err != nil {
					return clockEnd, err
				}
				if pasted {
					if !same {
						return clockEnd, errors.New("页面提示词状态未同步")
					}
					runtime.pointer.mu.Lock()
					runtime.pointer.edited = true
					runtime.pointer.mu.Unlock()
				}
				return clockEnd, nil
			},
		}
		if key, ok := strings.CutPrefix(step.types[0], "keydown:"); ok {
			actions[index].holds = key
		} else if key, ok := strings.CutPrefix(step.types[0], "keyup:"); ok {
			actions[index].frees = key
		}
	}
	return actions
}

// keyInput 仅在事件循环线程调用，以可信键盘向 target（prompt、result 或运行设置输入框）派发 types 事件并返回输入框值是否等于 text
func (runtime *Runtime) keyInput(target string, text string, typesJoined string) (bool, error) {
	state := runtime.agent
	returned, err := state.invoke(runtime.key, 0, mozjs.Object(state.keyInput), mozjs.String(text), mozjs.String(typesJoined), mozjs.String(target))
	if err != nil {
		state.release(err)
		return false, fmt.Errorf("派发键盘事件: %w", err)
	}
	return returned.Kind == mozjs.KindBool && returned.Bool, nil
}

// keyInputTimed 仅在分片线程调用，以单次 cgo 完成设表、可信键盘事件派发、任务后处理与读取结束时钟
func (runtime *Runtime) keyInputTimed(started, pace, limit float64, target string, text string, typesJoined string) (bool, float64, error) {
	state := runtime.agent
	state.depth++
	returned, clockEnd, err := state.cx.RunTimedCall(started, pace, limit, runtime.key, 0, state.track, state.notify, true,
		mozjs.Object(state.keyInput), mozjs.String(text), mozjs.String(typesJoined), mozjs.String(target))
	state.depth--
	if err != nil {
		state.release(err)
		return false, clockEnd, fmt.Errorf("派发键盘事件: %w", err)
	}
	return returned.Kind == mozjs.KindBool && returned.Bool, clockEnd, nil
}

// RerunProof 在 rounds 轮的对话上点击最后一轮的 Rerun 后为 SHA-256 digest 生成 fresh proof，与官网 Rerun 一样不写入提示词
func (runtime *Runtime) RerunProof(ctx context.Context, digest string, rounds int) (string, error) {
	runtime.pointer.mu.Lock()
	runtime.pointer.rounds = rounds
	runtime.pointer.mu.Unlock()
	return runtime.proof(ctx, digest, "", nil, runtime.rerunClick())
}

// proof 按 write 写入输入、按 click 派发可信点击，随后按账户节奏为 digest 生成 proof，返回前清空输入框
// 全部步骤排进此前的 VM 空闲区间，空闲不足时仅真实等待差额
// write 在事件循环线程中调用，idle 为扣除点击与取 proof 所需时间后剩余的空闲毫秒数
func (runtime *Runtime) proof(ctx context.Context, digest string, prompt string, write func(text string, idle float64) []action, click []pointerStep) (string, error) {
	lockStarted := time.Now()
	runtime.operationMu.Lock()
	defer runtime.operationMu.Unlock()
	locked := time.Now()
	prooftime.Observe(ctx, prooftime.Lock, locked.Sub(lockStarted))
	defer runtime.loop.post(func() {
		if value, err := runtime.agent.invoke(runtime.clear, 0); err == nil {
			runtime.agent.cx.ReleaseValue(value)
		} else {
			runtime.agent.release(err)
		}
	})
	var tail []action
	var delay time.Duration
	if click != nil {
		tail = runtime.pointerActions(click)
		delay = rhythm.Duration(runtime.rhythm.Sample().Proof)
	}
	result := make(chan snapshotResult, 1)
	var computeStarted time.Time
	cost := newProofCost()
	tail = append(tail, action{after: delay, span: cost, pace: proofPace(cost), runTimed: func(started, pace, limit float64) (float64, error) {
		computeStarted = time.Now()
		return runtime.runSnapshotTimed(started, pace, limit, digest, true, func(value string, err error) { result <- snapshotResult{value, err} })
	}})
	if err := runtime.performFitted(ctx, func(idle float64) []action {
		if write == nil {
			return tail
		}
		return append(write(prompt, idle-actionsNeed(tail)), tail...)
	}); err != nil {
		return "", err
	}
	select {
	case output := <-result:
		prooftime.Observe(ctx, prooftime.Interaction, computeStarted.Sub(locked))
		prooftime.Observe(ctx, prooftime.Compute, time.Since(computeStarted))
		return output.value, output.err
	case <-runtime.loop.done:
		return "", errors.New("WAA runtime 已关闭")
	case <-ctx.Done():
		return "", ctx.Err()
	}
}

// pointerActions 返回按 steps 的顺序与间隔以可信鼠标操作的各步，并为 press/release 配对标记 holds/frees 供取消时抬起
func (runtime *Runtime) pointerActions(steps []pointerStep) []action {
	actions := make([]action, len(steps))
	for index, step := range steps {
		actions[index] = action{
			after: step.delay,
			run:   func() error { return runtime.pointerInput(step) },
			runTimed: func(started, pace, limit float64) (float64, error) {
				return runtime.pointerInputTimed(started, pace, limit, step)
			},
		}
		switch step.action {
		case "press":
			actions[index].holds = "mouse"
		case "release":
			actions[index].frees = "mouse"
		}
	}
	return actions
}

// Replaced 在页面替换指针下元素时派发 Firefox 的 pointerover 与 mouseover，指针不在目标处时不派发
// 对应三种场景：Run/Stop 按钮切换、点击 Rerun 移除最后一轮、提交函数结果替换调用块
func (runtime *Runtime) Replaced(ctx context.Context) error {
	result := make(chan error, 1)
	if !runtime.loop.post(func() { result <- runtime.pointerInput(pointerStep{action: "replace"}) }) {
		return errors.New("WAA runtime 已关闭")
	}
	select {
	case err := <-result:
		return err
	case <-runtime.loop.done:
		return errors.New("WAA runtime 已关闭")
	case <-ctx.Done():
		return ctx.Err()
	}
}

// Streamed 在流式渲染使对话区内容于静止指针下移动时异步排入 pointerout/pointerover/mouseout/mouseover
// 仅当指针在对话区（Rerun 或提交函数结果后）生效，在 content 与 answer 间交替且每帧最多派发一组
func (runtime *Runtime) Streamed() {
	runtime.loop.post(func() { _ = runtime.pointerInput(pointerStep{action: "stream"}) })
}

// pointerInput 在事件循环中按 step 与页面当前的指针和焦点位置派发可信鼠标与焦点事件
func (runtime *Runtime) pointerInput(step pointerStep) error {
	from, to, blurred, focused, rounds, types := runtime.pointer.events(step, runtime.loop.wall())
	if len(types) == 0 {
		return nil
	}
	state := runtime.agent
	value, err := state.invoke(runtime.mouse, 0, mozjs.Object(state.mouseInput), mozjs.String(from), mozjs.String(to), mozjs.String(blurred), mozjs.String(focused), mozjs.Number(float64(rounds)), mozjs.String(strings.Join(types, ",")))
	if err != nil {
		state.release(err)
		return fmt.Errorf("派发鼠标事件: %w", err)
	}
	state.cx.ReleaseValue(value)
	return nil
}

// pointerInputTimed 仅在分片线程调用，以单次 cgo 完成设表、可信鼠标事件派发、任务后处理与读取结束时钟
func (runtime *Runtime) pointerInputTimed(started, pace, limit float64, step pointerStep) (float64, error) {
	at := time.Now().Add(time.Duration((started - mozjs.Now()) * float64(time.Millisecond)))
	from, to, blurred, focused, rounds, types := runtime.pointer.events(step, at)
	if len(types) == 0 {
		return started, nil
	}
	state := runtime.agent
	state.depth++
	_, clockEnd, err := state.cx.RunTimedCall(started, pace, limit, runtime.mouse, 0, state.track, state.notify, false,
		mozjs.Object(state.mouseInput), mozjs.String(from), mozjs.String(to), mozjs.String(blurred), mozjs.String(focused), mozjs.Number(float64(rounds)), mozjs.String(strings.Join(types, ",")))
	state.depth--
	if err != nil {
		state.release(err)
		return clockEnd, fmt.Errorf("派发鼠标事件: %w", err)
	}
	return clockEnd, nil
}

// Activate 记录一次用户点击或按键：此后 navigator.userActivation 的 hasBeenActive 为 true，5 秒内 isActive 为 true
func (runtime *Runtime) Activate(ctx context.Context) error {
	result := make(chan error, 1)
	if !runtime.loop.post(func() {
		value, err := runtime.agent.invoke(runtime.agent.activate, 0)
		if err != nil {
			runtime.agent.release(err)
			result <- fmt.Errorf("记录用户操作: %w", err)
			return
		}
		runtime.agent.cx.ReleaseValue(value)
		result <- nil
	}) {
		return errors.New("WAA runtime 已关闭")
	}
	select {
	case err := <-result:
		return err
	case <-runtime.loop.done:
		return errors.New("WAA runtime 已关闭")
	case <-ctx.Done():
		return ctx.Err()
	}
}

// SetLocalStorage 把页面外部写入的 localStorage 键值同步到当前活跃 VM 的顶层 Realm
func (runtime *Runtime) SetLocalStorage(ctx context.Context, key, value string) error {
	done := make(chan error, 1)
	if !runtime.loop.post(func() {
		res, err := runtime.agent.invoke(runtime.setStorage, 0, mozjs.String(key), mozjs.String(value))
		if err != nil {
			runtime.agent.release(err)
			done <- err
			return
		}
		runtime.agent.cx.ReleaseValue(res)
		done <- nil
	}) {
		return errors.New("WAA runtime 已关闭")
	}
	select {
	case err := <-done:
		return err
	case <-runtime.loop.done:
		return errors.New("WAA runtime 已关闭")
	case <-ctx.Done():
		return ctx.Err()
	}
}

// RefreshSnapshot 生成官网刷新 Waa/Create 时携带的无绑定 snapshot
// 按官网取 proof 耗时抽值并排进此前空闲区间，见 aistudio/waa/waa.md「6. 生命周期、运行数据与失败处理 / VM 生命周期」
func (runtime *Runtime) RefreshSnapshot(ctx context.Context) (string, error) {
	runtime.operationMu.Lock()
	defer runtime.operationMu.Unlock()
	result := make(chan snapshotResult, 1)
	cost := newProofCost()
	if err := runtime.perform(ctx, []action{{span: cost, pace: proofPace(cost), runTimed: func(started, pace, limit float64) (float64, error) {
		return runtime.runSnapshotTimed(started, pace, limit, "", false, func(value string, err error) { result <- snapshotResult{value, err} })
	}}}); err != nil {
		return "", err
	}
	select {
	case output := <-result:
		return output.value, output.err
	case <-runtime.loop.done:
		return "", errors.New("WAA runtime 已关闭")
	case <-ctx.Done():
		return "", ctx.Err()
	}
}

type snapshotResult struct {
	value string
	err   error
}

// runSnapshotTimed 仅在分片线程调用，在单次 cgo 中完成设表、调用 snapshot、排空微任务与处理拒绝
// 同步返回时当场记录指标并调用 finish；异步完成时暂存同步阶段 CPU 耗时，待 deliver 回调再结算
func (runtime *Runtime) runSnapshotTimed(started, pace, limit float64, digest string, hasDigest bool, finish func(string, error)) (float64, error) {
	state := runtime.agent
	runtime.nextResult++
	id := runtime.nextResult
	runtime.metrics = append(runtime.metrics, BotGuardMetric{Metric: "ec", Label: "n", Value: 1})
	var syncCPU float64
	runtime.results[id] = func(value string) {
		recordSnapshotCost(syncCPU)
		runtime.metrics = append(runtime.metrics,
			BotGuardMetric{Metric: "el", Label: "n", Value: math.Floor(runtime.loop.now() - started)},
			BotGuardMetric{Metric: "frs", Value: float64(len(value))})
		finish(value, nil)
	}
	state.depth++
	res, err := state.cx.RunSnapshot(started, pace, limit, runtime.runSnap, runtime.snapshot, digest, hasDigest, runtime.deliver, id, state.track, state.notify)
	state.depth--
	if err != nil {
		delete(runtime.results, id)
		state.release(err)
		return res.ClockEnd, fmt.Errorf("执行 WAA snapshot: %w", err)
	}
	if res.Done {
		delete(runtime.results, id)
		recordSnapshotCost(res.CPUMS)
		runtime.metrics = append(runtime.metrics,
			BotGuardMetric{Metric: "el", Label: "n", Value: math.Floor(res.ClockEnd - started)},
			BotGuardMetric{Metric: "frs", Value: float64(len(res.Proof))})
		finish(res.Proof, nil)
	} else {
		syncCPU = res.CPUMS
	}
	return res.ClockEnd, nil
}

// TakeMetrics 以宿主维护任务取出上次以来记录的 BotGuard 指标，不推进 VM 时钟且不占用空闲区间
// 排在当前时刻之前已入队的任务之后执行，对应官网包装层以 setTimeout(0) 上报的时机
func (runtime *Runtime) TakeMetrics(ctx context.Context) ([]BotGuardMetric, error) {
	result := make(chan []BotGuardMetric, 1)
	if !runtime.loop.postHost(func() {
		taken := runtime.metrics
		runtime.metrics = nil
		result <- taken
	}) {
		return nil, errors.New("WAA runtime 已关闭")
	}
	select {
	case metrics := <-result:
		return metrics, nil
	case <-runtime.loop.done:
		return nil, errors.New("WAA runtime 已关闭")
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

// cleanupOnThread 仅在分片线程调用，释放本 VM 全部根表句柄与原生回调，保留同分片共享资产与兄弟 VM
func (runtime *Runtime) cleanupOnThread() {
	if runtime.agent == nil || runtime.agent.cx == nil {
		return
	}
	cx := runtime.agent.cx
	cx.Release(runtime.snapshot)
	cx.Release(runtime.shutdown)
	cx.Release(runtime.prompt)
	cx.Release(runtime.mouse)
	cx.Release(runtime.key)
	cx.Release(runtime.clear)
	cx.Release(runtime.setStorage)
	cx.Release(runtime.runSnap)
	cx.Release(runtime.deliver)
	runtime.snapshot, runtime.shutdown, runtime.prompt, runtime.mouse, runtime.key, runtime.clear, runtime.setStorage, runtime.runSnap, runtime.deliver = 0, 0, 0, 0, 0, 0, 0, 0, 0
	clear(runtime.results)
	runtime.agent.close()
}

// Close 幂等结束 VM 生命周期并停止事件循环，可跨 goroutine 调用
// 先尝试执行 shutdown 回调（最多等 1 秒），再关闭循环并等待退出（最多等 1 秒）
// 超时仍未退出时按 vmID 调用 InterruptVM 定向中断，见 aistudio/waa/waa.md「6. 生命周期、运行数据与失败处理 / VM 生命周期」
func (runtime *Runtime) Close() {
	runtime.closeOnce.Do(func() {
		if runtime.shutdown != 0 {
			done := make(chan struct{})
			if runtime.loop.post(func() {
				if value, err := runtime.agent.invoke(runtime.shutdown, 0); err == nil {
					runtime.agent.cx.ReleaseValue(value)
				} else {
					runtime.agent.release(err)
				}
				close(done)
			}) {
				select {
				case <-done:
				case <-time.After(time.Second):
				}
			}
		}
		runtime.loop.close()
		select {
		case <-runtime.loop.exited:
		case <-time.After(time.Second):
			if runtime.agent != nil {
				runtime.agent.cx.InterruptVM(runtime.loop.vmID)
			}
		}
	})
}
