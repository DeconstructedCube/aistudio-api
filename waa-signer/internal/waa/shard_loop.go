package waa

import (
	"container/heap"
	"math"
	"runtime"
	"time"

	"github.com/Mag1cFall/AIStudio2API/internal/waa/mozjs"
)

type shardLoopState struct {
	timer          *time.Timer
	idleTimer      *time.Timer
	lastBusy       time.Time
	idleGCDone     bool
	longIdleGCDone bool
	needMaybeGC    bool
}

func (st *shardLoopState) markBusy() {
	st.needMaybeGC = true
	st.lastBusy = time.Now()
	st.idleGCDone = false
	st.longIdleGCDone = false
}

// removeFromPoolLocked 在已按 shardPool.mu -> waaShard.mu 顺序加锁的前提下将当前分片标记关闭并从池中摘除
func (shard *waaShard) removeFromPoolLocked() {
	shard.closed = true
	close(shard.done)
	for i, s := range shard.pool.shards {
		if s == shard {
			shard.pool.shards = append(shard.pool.shards[:i], shard.pool.shards[i+1:]...)
			break
		}
	}
}

// handleClosing 清理已标记关闭的 VM；若分片已空载则摘除分片并关闭 JSContext，返回 true 表示循环应退出
func (shard *waaShard) handleClosing(closing []*eventLoop) bool {
	for _, vm := range closing {
		if shard.activeVM == vm {
			shard.activeVM = nil
			shard.cx.SetActiveVM(0)
			shard.cx.SetMicrotaskReporter(0)
			shard.cx.SetTrustedTypes(0, false)
			shard.cx.ClearRejections()
		}
		if vm.cleanup != nil {
			vm.cleanup()
		}
		close(vm.exited)
	}
	shard.pool.mu.Lock()
	shard.mu.Lock()
	for _, vm := range closing {
		delete(shard.vms, vm)
	}
	empty := len(shard.vms) == 0 && len(shard.closing) == 0
	if empty {
		shard.removeFromPoolLocked()
	} else {
		shard.needCloseGC = true
	}
	shard.mu.Unlock()
	shard.pool.mu.Unlock()
	if empty {
		shard.cx.Close()
		shard.cx = nil
		return true
	}
	return false
}

// pruneReadyLocked 在持有 shard.mu 时清理队首已取消的任务并校准最早可执行时刻
func (shard *waaShard) pruneReadyLocked() {
	for len(shard.ready) > 0 {
		vm := shard.ready[0]
		for len(vm.tasks) > 0 && vm.tasks[0].halt != nil && *vm.tasks[0].halt {
			heap.Pop(&vm.tasks)
		}
		if vm.closed || len(vm.tasks) == 0 {
			heap.Pop(&shard.ready)
			continue
		}
		head := vm.tasks[0]
		started := max(head.at, vm.last)
		readyAt := started + clockLead(head.limit, head.pace)
		if readyAt != vm.heapReadyAt || head.seq != vm.heapSeq {
			vm.heapReadyAt = readyAt
			vm.heapSeq = head.seq
			heap.Fix(&shard.ready, 0)
			continue
		}
		break
	}
}

// runIdleOrGC 在就绪队列为空时依次处理关闭后 GC、MaybeGC、空闲普通 GC 与长时间空闲收缩 GC；返回 true 表示分片已退出
func (shard *waaShard) runIdleOrGC(st *shardLoopState) bool {
	if shard.needCloseGC {
		shard.needCloseGC = false
		st.needMaybeGC = false
		shard.mu.Unlock()
		// VM 关闭后仅做保留 JIT 的普通 GC，避免丢弃同分片兄弟账户的热 JIT 代码
		shard.cx.GC()
		shard.lastGC = time.Now()
		return false
	}
	if st.needMaybeGC {
		st.needMaybeGC = false
		shard.mu.Unlock()
		// 在任务批次结束后、进入空闲前检查共享 Zone 堆阈值，既不计入 VM 时钟也不打断交互连发
		shard.busy.Store(true)
		shard.cx.MaybeGC()
		shard.busy.Store(false)
		return false
	}
	shard.mu.Unlock()
	var gcWait time.Duration
	if !st.longIdleGCDone && time.Until(st.lastBusy.Add(longIdleGCDelay)) <= 0 {
		// 连续空闲满 longIdleGCDelay 后执行收缩 GC，丢弃 JIT 代码并归还空闲内存
		shard.cx.ShrinkGC()
		shard.lastGC = time.Now()
		st.idleGCDone = true
		st.longIdleGCDone = true
		return false
	}
	if !st.idleGCDone {
		gcWait = time.Until(st.lastBusy.Add(idleGCDelay))
		if gcWait <= 0 {
			shard.cx.GC()
			shard.lastGC = time.Now()
			st.idleGCDone = true
			return false
		}
	}
	if !st.longIdleGCDone {
		wait := time.Until(st.lastBusy.Add(longIdleGCDelay))
		if gcWait == 0 || wait < gcWait {
			gcWait = wait
		}
	}
	if gcWait > 0 {
		if st.idleTimer == nil {
			st.idleTimer = time.NewTimer(gcWait)
		} else {
			st.idleTimer.Reset(gcWait)
		}
		select {
		case <-st.idleTimer.C:
		case <-shard.wake:
			st.idleTimer.Stop()
		case <-shard.done:
			st.idleTimer.Stop()
			return true
		}
		return false
	}
	select {
	case <-shard.wake:
	case <-shard.done:
		return true
	}
	return false
}

// activateLoopVM 在切换到不同 VM 时调用其 activate 回调，同 VM 仅清理中断标记
func (shard *waaShard) activateLoopVM(vm *eventLoop) {
	if shard.activeVM != vm {
		if vm.activate != nil {
			vm.activate()
		}
		shard.activeVM = vm
	} else {
		shard.cx.ClearInterrupt()
	}
}

// runNextTask 执行已出队的单个任务并在非宿主任务结束后推进 VM 时钟与续排后续步骤
func (shard *waaShard) runNextTask(vm *eventLoop, next *task, started float64, st *shardLoopState) {
	shard.activateLoopVM(vm)
	if next.host {
		next.job()
		return
	}
	pace := next.pace
	if pace == 0 {
		pace = taskPace()
	}
	limit := math.Inf(1)
	if next.limit > 0 {
		limit = next.limit
	}
	var clockEnd float64
	shard.busy.Store(true)
	if next.customRun != nil {
		clockEnd = next.customRun(started, pace, limit)
	} else {
		mozjs.SetClock(started, pace, limit)
		next.job()
		if vm.afterTask != nil {
			vm.afterTask()
		}
		clockEnd = mozjs.Clock()
	}
	shard.busy.Store(false)
	st.markBusy()
	shard.mu.Lock()
	vm.last = clockEnd
	if len(vm.tasks) > 0 {
		shard.syncVMReadyLocked(vm)
	}
	shard.mu.Unlock()

	if len(next.rest) > 0 && (next.halt == nil || !*next.halt) {
		step := next.rest[0]
		vm.push(&task{
			at:        started + milliseconds(step.after),
			job:       step.job,
			customRun: step.customRun,
			pace:      step.pace,
			limit:     stepLimit(step, next.rest[1:]),
			rest:      next.rest[1:],
			halt:      step.halt,
		})
	}
}

// drainDispatchables 逐条取出后台异步完成任务，先按所属 VM 激活宿主状态与时钟再执行回调、微任务与任务收尾
// 所属 VM 已关闭时以 shuttingDown 中止释放任务，不触发回调；队列为空时无锁快返
func (shard *waaShard) drainDispatchables(st *shardLoopState) {
	for {
		vmID, ok := shard.cx.PeekDispatchable()
		if !ok {
			return
		}
		if vmID == 0 {
			shard.cx.RunNextDispatchable(false)
			continue
		}
		var vm *eventLoop
		var started float64
		shard.mu.Lock()
		for candidate := range shard.vms {
			if candidate.vmID == vmID && !candidate.closed {
				vm = candidate
				started = max(mozjs.Now(), candidate.last)
				break
			}
		}
		shard.mu.Unlock()
		if vm == nil {
			shard.cx.RunNextDispatchable(true)
			continue
		}
		if wait := started - mozjs.Now(); wait > 0 {
			time.Sleep(time.Duration(wait * float64(time.Millisecond)))
		}
		shard.activateLoopVM(vm)
		shard.busy.Store(true)
		mozjs.SetClock(started, taskPace(), math.Inf(1))
		shard.cx.RunNextDispatchable(false)
		if vm.afterTask != nil {
			vm.afterTask()
		}
		clockEnd := mozjs.Clock()
		shard.busy.Store(false)
		st.markBusy()
		shard.mu.Lock()
		vm.last = clockEnd
		if len(vm.tasks) > 0 {
			shard.syncVMReadyLocked(vm)
		}
		shard.mu.Unlock()
	}
}

// run 是分片专属的 OS 线程主循环：锁定线程确保 JSContext 全程单线程访问并在退出前同线程销毁
// 每轮先排空后台异步任务与 closing 队列，再按最小堆调度到期任务，空载后依次按 5 min / 30 min 触发普通与收缩 GC
func (shard *waaShard) run() {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	defer close(shard.exited)

	if err := shard.initOnThread(); err != nil {
		shard.initErr = err
		close(shard.inited)
		shard.drainAllOnFail()
		return
	}
	close(shard.inited)

	st := &shardLoopState{
		lastBusy:       time.Now(),
		idleGCDone:     true,
		longIdleGCDone: true,
	}
	defer func() {
		if st.timer != nil {
			st.timer.Stop()
		}
		if st.idleTimer != nil {
			st.idleTimer.Stop()
		}
	}()

	for {
		shard.drainDispatchables(st)
		shard.mu.Lock()
		if len(shard.closing) > 0 {
			closing := shard.closing
			shard.closing = nil
			shard.mu.Unlock()
			if shard.handleClosing(closing) {
				return
			}
			continue
		}

		shard.pruneReadyLocked()
		if len(shard.ready) == 0 {
			if shard.runIdleOrGC(st) {
				return
			}
			continue
		}

		vm := shard.ready[0]
		next := vm.tasks[0]
		started := max(next.at, vm.last)
		if wait := vm.heapReadyAt - mozjs.Now(); wait > 0 {
			if st.needMaybeGC {
				st.needMaybeGC = false
				shard.mu.Unlock()
				shard.busy.Store(true)
				shard.cx.MaybeGC()
				shard.busy.Store(false)
				continue
			}
			shard.mu.Unlock()
			if st.timer == nil {
				st.timer = time.NewTimer(time.Duration(wait * float64(time.Millisecond)))
			} else {
				st.timer.Reset(time.Duration(wait * float64(time.Millisecond)))
			}
			select {
			case <-st.timer.C:
			case <-shard.wake:
				st.timer.Stop()
			case <-shard.done:
				st.timer.Stop()
				return
			}
			continue
		}

		heap.Pop(&vm.tasks)
		shard.syncVMReadyLocked(vm)
		shard.mu.Unlock()

		shard.runNextTask(vm, next, started, st)
	}
}

// drainAllOnFail 在分片初始化失败时按 shardPool.mu -> waaShard.mu 锁序摘除分片，并唤醒全部已登记 VM 的 exited
func (shard *waaShard) drainAllOnFail() {
	shard.pool.mu.Lock()
	shard.mu.Lock()
	shard.removeFromPoolLocked()
	var all []*eventLoop
	for vm := range shard.vms {
		all = append(all, vm)
	}
	shard.vms = nil
	shard.closing = nil
	shard.mu.Unlock()
	shard.pool.mu.Unlock()
	for _, vm := range all {
		close(vm.exited)
	}
}
