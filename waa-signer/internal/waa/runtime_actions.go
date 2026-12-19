package waa

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"time"

	"github.com/Mag1cFall/AIStudio2API/internal/waa/mozjs"
)

func callOnLoop[T any](ctx context.Context, loop *eventLoop, post func(func()) bool, fn func() (T, error)) (T, error) {
	type outcome struct {
		value T
		err   error
	}
	result := make(chan outcome, 1)
	if !post(func() {
		value, err := fn()
		result <- outcome{value: value, err: err}
	}) {
		var zero T
		return zero, errors.New("WAA runtime 已关闭")
	}
	select {
	case out := <-result:
		return out.value, out.err
	case <-loop.done:
		var zero T
		return zero, errors.New("WAA runtime 已关闭")
	case <-ctx.Done():
		var zero T
		return zero, ctx.Err()
	}
}

func runOnLoop(ctx context.Context, loop *eventLoop, fn func() error) error {
	_, err := callOnLoop(ctx, loop, loop.post, func() (struct{}, error) {
		return struct{}{}, fn()
	})
	return err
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

// fillPrompt 返回向页面提示词输入框写入文本并派发 input/change 的一步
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

// Activate 记录一次用户点击或按键：此后 navigator.userActivation 的 hasBeenActive 为 true，5 秒内 isActive 为 true
func (runtime *Runtime) Activate(ctx context.Context) error {
	return runOnLoop(ctx, runtime.loop, func() error {
		value, err := runtime.agent.invoke(runtime.agent.activate, 0)
		if err != nil {
			runtime.agent.release(err)
			return fmt.Errorf("记录用户操作: %w", err)
		}
		runtime.agent.cx.ReleaseValue(value)
		return nil
	})
}

// SetLocalStorage 把页面外部写入的 localStorage 键值同步到当前活跃 VM 的顶层 Realm
func (runtime *Runtime) SetLocalStorage(ctx context.Context, key, value string) error {
	return runOnLoop(ctx, runtime.loop, func() error {
		res, err := runtime.agent.invoke(runtime.setStorage, 0, mozjs.String(key), mozjs.String(value))
		if err != nil {
			runtime.agent.release(err)
			return err
		}
		runtime.agent.cx.ReleaseValue(res)
		return nil
	})
}

// TakeMetrics 以宿主维护任务取出上次以来记录的 BotGuard 指标，不推进 VM 时钟且不占用空闲区间
// 排在当前时刻之前已入队的任务之后执行，对应官网包装层以 setTimeout(0) 上报的时机
func (runtime *Runtime) TakeMetrics(ctx context.Context) ([]BotGuardMetric, error) {
	return callOnLoop(ctx, runtime.loop, runtime.loop.postHost, func() ([]BotGuardMetric, error) {
		taken := runtime.metrics
		runtime.metrics = nil
		return taken, nil
	})
}
