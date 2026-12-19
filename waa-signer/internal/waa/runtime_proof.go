package waa

import (
	"context"
	"errors"
	"fmt"
	"math"
	"time"

	"github.com/Mag1cFall/AIStudio2API/internal/waa/prooftime"
	"github.com/Mag1cFall/AIStudio2API/internal/waa/rhythm"
)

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

// SubmitProof 按官网提交函数结果的顺序点击函数响应输入框、粘贴 result 并提交，随后为 SHA-256 digest 生成 fresh proof
// rounds 为当前对话轮数，用于定位最后一轮函数调用块
func (runtime *Runtime) SubmitProof(ctx context.Context, digest string, result string, rounds int) (string, error) {
	runtime.pointer.mu.Lock()
	runtime.pointer.rounds = rounds
	runtime.pointer.mu.Unlock()
	return runtime.proof(ctx, digest, result, func(text string, _ float64) []action {
		return append(runtime.pointerActions(runtime.click("result")), runtime.pasteInto("result", text)...)
	}, runtime.click("submit"))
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

// RefreshSnapshot 生成官网刷新 Waa/Create 时携带的无绑定 snapshot，按官网取 proof 耗时抽值并排进此前空闲区间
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
