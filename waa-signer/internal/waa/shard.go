package waa

import (
	"container/heap"
	"fmt"
	"math"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/Mag1cFall/AIStudio2API/internal/waa/mozjs"
)

func defaultMaxShards() int {
	n := runtime.GOMAXPROCS(0) / 2
	if n < 2 {
		return 2
	}
	if n > 6 {
		return 6
	}
	return n
}

// maxShards 是进程内共享 SpiderMonkey JSContext 的分片上限，默认取 GOMAXPROCS/2 并钳位到 [2, 6]
var maxShards = defaultMaxShards()

// nextVMID 为每个挂载到分片的 VM 分配进程内唯一编号（从 1 起），0 表示无活跃 VM
var nextVMID atomic.Uint64

// shardPool 管理进程内按需创建、空载自动回收的 SpiderMonkey 分片池
// 锁序：须先获取 shardPool.mu，再获取任意 waaShard.mu，禁止反序加锁
type shardPool struct {
	mu     sync.Mutex
	shards []*waaShard
	nextID int
}

var defaultShardPool = &shardPool{}

// acquire 为新 VM 选定分片并登记事件循环，调用方须在 VM 结束时调用 loop.close 并等待 loop.exited
// 未达 maxShards 时优先新建分片并行执行；达上限后优先选空闲分片，其次选挂载 VM 与排队任务最少者
// 阻塞至目标分片初始化完成，初始化失败时自动清理已登记的 loop 并返回错误
func (pool *shardPool) acquire() (*waaShard, *eventLoop, error) {
	pool.mu.Lock()
	var chosen *waaShard
	var chosenIdle bool
	active := 0
	minLoad := math.MaxInt
	minQueued := math.MaxInt
	for _, shard := range pool.shards {
		shard.mu.Lock()
		load := len(shard.vms)
		queued := len(shard.ready)
		closed := shard.closed
		shard.mu.Unlock()
		if closed {
			continue
		}
		active++
		idle := queued == 0 && !shard.busy.Load()
		if chosen == nil ||
			(idle && !chosenIdle) ||
			(idle == chosenIdle && (load < minLoad || (load == minLoad && queued < minQueued))) {
			chosen = shard
			chosenIdle = idle
			minLoad = load
			minQueued = queued
		}
	}
	if chosen == nil || active < maxShards {
		pool.nextID++
		chosen = newWaaShard(pool, pool.nextID)
		pool.shards = append(pool.shards, chosen)
	}
	loop := &eventLoop{
		shard:   chosen,
		vmID:    nextVMID.Add(1),
		heapIdx: -1,
		done:    make(chan struct{}),
		exited:  make(chan struct{}),
	}
	chosen.mu.Lock()
	chosen.vms[loop] = struct{}{}
	chosen.mu.Unlock()
	pool.mu.Unlock()

	<-chosen.inited
	if chosen.initErr != nil {
		loop.close()
		<-loop.exited
		return nil, nil, chosen.initErr
	}
	return chosen, loop, nil
}

// readyVMHeap 按各 VM 队首任务的真实可执行时刻与入队序号排序的小顶堆，仅在持有 waaShard.mu 时读写
type readyVMHeap []*eventLoop

func (h readyVMHeap) Len() int { return len(h) }
func (h readyVMHeap) Less(i, j int) bool {
	return h[i].heapReadyAt < h[j].heapReadyAt ||
		(h[i].heapReadyAt == h[j].heapReadyAt && h[i].heapSeq < h[j].heapSeq)
}
func (h readyVMHeap) Swap(i, j int) {
	h[i], h[j] = h[j], h[i]
	h[i].heapIdx = i
	h[j].heapIdx = j
}
func (h *readyVMHeap) Push(x any) {
	vm := x.(*eventLoop)
	vm.heapIdx = len(*h)
	*h = append(*h, vm)
}
func (h *readyVMHeap) Pop() any {
	old := *h
	n := len(old)
	vm := old[n-1]
	old[n-1] = nil
	vm.heapIdx = -1
	*h = old[:n-1]
	return vm
}

// waaShard 在固定 OS 线程上为多个账户 VM 共享同一 JSContext、只读形状表与宿主脚本
// 并发与通道约定：
//   - mu 保护 vms、ready、closing、seq、closed、needCloseGC 及各挂载 eventLoop 的队列与状态，锁序位于 shardPool.mu 之后
//   - wake（容量 1）用于跨 goroutine 或后台异步任务非阻塞唤醒分片循环
//   - inited 在 initOnThread 完成后关闭，此后 initErr 对其他 goroutine 只读可见
//   - done 在空载摘除分片或初始化失败时关闭；exited 在分片 OS 线程退出时关闭；busy 标记非宿主任务执行中供无锁判空
type waaShard struct {
	pool        *shardPool
	id          int
	mu          sync.Mutex
	vms         map[*eventLoop]struct{}
	ready       readyVMHeap
	closing     []*eventLoop
	seq         uint64
	wake        chan struct{}
	done        chan struct{}
	exited      chan struct{}
	closed      bool
	needCloseGC bool

	inited  chan struct{}
	initErr error
	busy    atomic.Bool

	// 以下字段中 cx 创建后不变（支持跨线程 Interrupt/InterruptVM），其余字段仅在分片锁定的 OS 线程中读写
	cx               *mozjs.Context
	anchor           mozjs.Handle
	shape            mozjs.Handle
	statelessNatives mozjs.Handle
	installDOM       mozjs.Handle
	installHost      mozjs.Handle
	buildHost        mozjs.Handle
	controlsFactory  mozjs.Handle
	curLocale        string
	activeVM         *eventLoop
	lastGC           time.Time
}

// gcIfDue 仅在分片线程调用，以 5 秒窗口合并相近完成的初始化普通 GC（保留 JIT）
func (shard *waaShard) gcIfDue() {
	now := time.Now()
	if now.Sub(shard.lastGC) < 5*time.Second {
		return
	}
	shard.lastGC = now
	shard.cx.GC()
}

func newWaaShard(pool *shardPool, id int) *waaShard {
	shard := &waaShard{
		pool:   pool,
		id:     id,
		vms:    make(map[*eventLoop]struct{}),
		wake:   make(chan struct{}, 1),
		done:   make(chan struct{}),
		exited: make(chan struct{}),
		inited: make(chan struct{}),
	}
	go shard.run()
	return shard
}

// initOnThread 在已锁定的分片 OS 线程上创建 1 GiB 堆上限的 JSContext 与锚点 Realm，并初始化共享资产
func (shard *waaShard) initOnThread() error {
	cx, err := mozjs.NewContext(mozjs.Options{HeapBytes: 1 << 30})
	if err != nil {
		return err
	}
	shard.cx = cx
	cx.SetAsyncWake(shard.signalWake)
	anchor, err := cx.NewGlobal(0, "UTC", "")
	if err != nil {
		cx.Close()
		shard.cx = nil
		return fmt.Errorf("编译 WAA Realm 宿主: %w", err)
	}
	shard.anchor = anchor
	cx.SetAnchorGlobal(anchor)
	if err := shard.initSharedAssets(); err != nil {
		cx.Close()
		shard.cx = nil
		return err
	}
	cx.ShrinkGC()
	return nil
}

// initSharedAssets 在分片锚点 Realm 中编译只读宿主脚本、解析共享形状表并登记无状态 Go 原生函数
func (shard *waaShard) initSharedAssets() error {
	cx := shard.cx
	anchor := shard.anchor
	var err error
	if shard.installDOM, err = handleOf(cx.Evaluate(anchor, domJavaScript, hostScriptName, 1)); err != nil {
		return fmt.Errorf("编译 WAA DOM 宿主: %w", err)
	}
	if shard.installHost, err = handleOf(cx.Evaluate(anchor, hostJavaScript, hostScriptName, 1)); err != nil {
		return fmt.Errorf("编译 WAA Realm 宿主: %w", err)
	}
	if shard.buildHost, err = handleOf(cx.Evaluate(anchor, smHostJavaScript, hostScriptName, 1)); err != nil {
		return fmt.Errorf("编译 WAA 宿主接口: %w", err)
	}
	if shard.controlsFactory, err = handleOf(cx.Evaluate(anchor, pageControlsFactoryScript, hostScriptName, 1)); err != nil {
		return fmt.Errorf("编译 WAA 页面操作脚本: %w", err)
	}
	natives, err := cx.NewObject(anchor)
	if err != nil {
		return err
	}
	shard.statelessNatives = natives
	if err := cx.InstallHostNatives(natives); err != nil {
		return err
	}
	for name, native := range statelessHostNatives() {
		fn, err := cx.NewFunction(anchor, name, native.arity, native.call)
		if err != nil {
			return err
		}
		err = cx.Set(natives, name, mozjs.Object(fn))
		cx.Release(fn)
		if err != nil {
			return err
		}
	}
	shape, err := firefoxShape()
	if err != nil {
		return fmt.Errorf("读取 Firefox 形状表: %w", err)
	}
	initShapeFn, err := handleOf(cx.Evaluate(anchor, shardShapeInitScript, hostScriptName, 1))
	if err != nil {
		return fmt.Errorf("编译 WAA DOM 宿主: %w", err)
	}
	defer cx.Release(initShapeFn)
	shapeJSON := strings.Join(shape.parts, closurePlaceholder)
	shapeVal, err := handleOf(cx.Call(initShapeFn, 0, mozjs.String(shapeJSON), mozjs.String(shape.names), mozjs.Object(natives)))
	if err != nil {
		return fmt.Errorf("读取 Firefox 形状表: %w", err)
	}
	shard.shape = shapeVal
	return nil
}

// syncVMReadyLocked 在持有 shard.mu 时同步 vm 在 shard.ready 堆中的位置
func (shard *waaShard) syncVMReadyLocked(vm *eventLoop) {
	if vm.closed || len(vm.tasks) == 0 {
		if vm.heapIdx >= 0 {
			heap.Remove(&shard.ready, vm.heapIdx)
		}
		return
	}
	head := vm.tasks[0]
	started := max(head.at, vm.last)
	vm.heapReadyAt = started + clockLead(head.limit, head.pace)
	vm.heapSeq = head.seq
	if vm.heapIdx < 0 {
		heap.Push(&shard.ready, vm)
	} else {
		heap.Fix(&shard.ready, vm.heapIdx)
	}
}

func (shard *waaShard) signalWake() {
	select {
	case shard.wake <- struct{}{}:
	default:
	}
}
