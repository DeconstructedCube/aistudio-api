package waa

import (
	"context"
	"fmt"
	"strings"
	"sync"
	"time"

	"github.com/Mag1cFall/AIStudio2API/internal/waa/mozjs"
	"github.com/Mag1cFall/AIStudio2API/internal/waa/rhythm"
)

// Pointer 记录页面上可信指针与焦点所在位置，由同一页面先后新建的 VM 共用
// 所有状态由内部 mu 保护，可跨 goroutine 安全访问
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
	return runOnLoop(ctx, runtime.loop, func() error {
		return runtime.pointerInput(pointerStep{action: "replace"})
	})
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
