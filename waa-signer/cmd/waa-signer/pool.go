package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/Mag1cFall/AIStudio2API/internal/aistudio"
	"github.com/Mag1cFall/AIStudio2API/internal/camoufoxnative"
)

// maxWorkerAge 限定热 Worker 的最长复用时长：常驻数小时后，官网构建号与 visitId 会老化，
// 继续复用只会签出 403 的旧快照，因此超龄后回收并重新冷启动加载最新页面与 VM。
const maxWorkerAge = 6 * time.Hour

// poolWorker 只暴露池和请求处理需要的操作，离线测试可使用内存 Worker。
type poolWorker interface {
	State() aistudio.WorkerState
	Close() error
	BrowserStorageState(context.Context) (aistudio.StorageState, error)
	ProofByDigest(context.Context, string, string) (string, http.Header, error)
	ProtocolHeaders(context.Context, string) (http.Header, error)
	Prepare(context.Context, aistudio.ProtectedRequest) (aistudio.PreparedProtectedRequest, error)
	SendProtected(context.Context, aistudio.ProtectedRequest) (*aistudio.RPCResponse, error)
}

type workerFactory func(context.Context, string, camoufoxnative.Options, aistudio.StorageState) (poolWorker, error)

type workerEntry struct {
	mu               sync.Mutex
	workerMu         sync.RWMutex
	worker           poolWorker
	inputFingerprint string
	inputCookies     map[cookieIdentity][]fingerprintCookie
	statePath        string
	authUser         int
	proxy            string
	createdAt        time.Time
	lastUsed         time.Time
}

func (entry *workerEntry) workerSnapshot() poolWorker {
	entry.workerMu.RLock()
	defer entry.workerMu.RUnlock()
	return entry.worker
}

func (entry *workerEntry) setWorker(worker poolWorker) {
	entry.workerMu.Lock()
	defer entry.workerMu.Unlock()
	entry.worker = worker
}

type WorkerPool struct {
	mu       sync.RWMutex
	entries  map[string]*workerEntry
	stateDir string
	proxy    string
	locale   string
	timezone string
	factory  workerFactory
}

func NewWorkerPool(stateDir, proxy, locale, timezone string) *WorkerPool {
	return &WorkerPool{
		entries:  make(map[string]*workerEntry),
		stateDir: stateDir,
		proxy:    proxy,
		locale:   locale,
		timezone: timezone,
		factory:  createNativeWorker,
	}
}

func createNativeWorker(ctx context.Context, key string, opts camoufoxnative.Options, state aistudio.StorageState) (poolWorker, error) {
	if err := os.MkdirAll(filepath.Dir(opts.StorageStatePath), 0o755); err != nil {
		return nil, fmt.Errorf("创建账户状态目录失败: %w", err)
	}
	if err := aistudio.WriteStorageState(opts.StorageStatePath, state); err != nil {
		return nil, fmt.Errorf("写入 storage-state.json 失败: %w", err)
	}
	worker, err := aistudio.NewSpiderMonkeyWorker(ctx, key, opts)
	if err != nil {
		return nil, err
	}
	return worker, nil
}

func (p *WorkerPool) CloseAll() {
	p.mu.Lock()
	entries := make([]*workerEntry, 0, len(p.entries))
	for _, entry := range p.entries {
		entries = append(entries, entry)
	}
	p.entries = make(map[string]*workerEntry)
	p.mu.Unlock()

	for _, entry := range entries {
		entry.mu.Lock()
		if worker := entry.workerSnapshot(); worker != nil {
			_ = worker.Close()
			entry.setWorker(nil)
		}
		entry.inputFingerprint = ""
		entry.inputCookies = nil
		entry.mu.Unlock()
	}
}

func (p *WorkerPool) ActiveCount() int {
	p.mu.RLock()
	entries := make([]*workerEntry, 0, len(p.entries))
	for _, entry := range p.entries {
		entries = append(entries, entry)
	}
	p.mu.RUnlock()
	count := 0
	for _, entry := range entries {
		if worker := entry.workerSnapshot(); worker != nil {
			st := worker.State()
			if st.Phase == aistudio.WorkerReady || st.Phase == aistudio.WorkerBusy {
				count++
			}
		}
	}
	return count
}

func accountKeyFromState(state aistudio.StorageState, authUser int) string {
	now := time.Now()
	seed, ok := state.CookieValue("SAPISID", "https://aistudio.google.com/", now)
	if !ok || seed == "" {
		seed, _ = state.CookieValue("__Secure-3PAPISID", "https://aistudio.google.com/", now)
	}
	if seed == "" {
		seed, _ = state.CookieValue("SID", "https://aistudio.google.com/", now)
	}
	sum := sha256.Sum256([]byte(seed))
	return fmt.Sprintf("acc_%s_u%d", hex.EncodeToString(sum[:6]), authUser)
}

type cookieIdentity struct {
	Domain string
	Path   string
	Name   string
}

type cookieFingerprints struct {
	input   string
	cookies map[cookieIdentity][]fingerprintCookie
}

type fingerprintCookie struct {
	Name     string
	Value    string
	Domain   string
	Path     string
	HTTPOnly bool
	Secure   bool
	RPC      bool
}

func effectiveCookieFingerprint(state aistudio.StorageState) (cookieFingerprints, error) {
	now := time.Now()
	header, err := state.CookieHeader(generateContentURL, now)
	if err != nil {
		return cookieFingerprints{}, err
	}
	if header == "" {
		return cookieFingerprints{}, fmt.Errorf("没有可用于上游 RPC 的有效 Cookie")
	}
	all := make([]fingerprintCookie, 0, len(state.Cookies))
	for _, cookie := range state.Cookies {
		if cookie.Value == "" || cookie.Expires >= 0 && cookie.Expires <= float64(now.UnixNano())/1e9 {
			continue
		}
		single := aistudio.StorageState{Cookies: []aistudio.StateCookie{cookie}}
		rpcHeader, headerErr := single.CookieHeader(generateContentURL, now)
		if headerErr != nil {
			return cookieFingerprints{}, headerErr
		}
		all = append(all, fingerprintCookie{
			Name: cookie.Name, Value: cookie.Value,
			Domain: strings.ToLower(strings.TrimPrefix(cookie.Domain, ".")), Path: cookie.Path,
			HTTPOnly: cookie.HTTPOnly, Secure: cookie.Secure, RPC: rpcHeader != "",
		})
	}
	sort.SliceStable(all, func(left, right int) bool {
		a, b := all[left], all[right]
		if a.Domain != b.Domain {
			return a.Domain < b.Domain
		}
		if a.Path != b.Path {
			return a.Path < b.Path
		}
		return a.Name < b.Name
	})
	encoded, err := json.Marshal(all)
	if err != nil {
		return cookieFingerprints{}, err
	}
	groups := make(map[cookieIdentity][]fingerprintCookie)
	for _, cookie := range all {
		key := cookieIdentity{Domain: cookie.Domain, Path: cookie.Path, Name: cookie.Name}
		groups[key] = append(groups[key], cookie)
	}
	sum := sha256.Sum256(encoded)
	return cookieFingerprints{input: hex.EncodeToString(sum[:]), cookies: groups}, nil
}

func sameCookieGroup(left, right []fingerprintCookie) bool {
	if len(left) != len(right) {
		return false
	}
	for index, cookie := range left {
		if cookie != right[index] {
			return false
		}
	}
	return true
}

func cookieMetadataExplicit(rawCookies string) bool {
	text := strings.TrimSpace(strings.TrimPrefix(rawCookies, string(rune(0xFEFF))))
	return strings.HasPrefix(text, "[") || strings.HasPrefix(text, "{") || strings.Contains(text, "\t")
}

var perResponseRollingCookieNames = map[string]bool{
	"SIDCC":            true,
	"__Secure-1PSIDCC": true,
	"__Secure-3PSIDCC": true,
}

func matchesCurrentCredentials(input, previous, current []fingerprintCookie, explicitMetadata bool) bool {
	if len(input) != len(current) {
		return false
	}
	for index, cookie := range input {
		active := current[index]
		if cookie.Name != active.Name || cookie.Domain != active.Domain || cookie.Path != active.Path {
			return false
		}
		if cookie.Value != active.Value && !perResponseRollingCookieNames[cookie.Name] {
			return false
		}
		if !explicitMetadata {
			continue
		}
		if len(previous) != len(input) {
			if cookie.HTTPOnly != active.HTTPOnly || cookie.Secure != active.Secure {
				return false
			}
			continue
		}
		old := previous[index]
		if cookie.HTTPOnly != old.HTTPOnly && cookie.HTTPOnly != active.HTTPOnly ||
			cookie.Secure != old.Secure && cookie.Secure != active.Secure {
			return false
		}
	}
	return true
}

func cookieUpdatesMatchCurrent(input, previous, current map[cookieIdentity][]fingerprintCookie, explicitMetadata bool) bool {
	for key, incoming := range input {
		if !sameCookieGroup(incoming, previous[key]) && !matchesCurrentCredentials(incoming, previous[key], current[key], explicitMetadata) {
			return false
		}
	}
	for key, old := range previous {
		if _, exists := input[key]; exists {
			continue
		}
		if len(old) > 0 && !old[0].RPC {
			continue
		}
		if len(current[key]) > 0 {
			return false
		}
	}
	return true
}

func retainUnsentCookieInputs(previous, input map[cookieIdentity][]fingerprintCookie) map[cookieIdentity][]fingerprintCookie {
	next := make(map[cookieIdentity][]fingerprintCookie, len(input))
	for key, cookies := range input {
		next[key] = append([]fingerprintCookie(nil), cookies...)
	}
	for key, cookies := range previous {
		if _, exists := next[key]; !exists && len(cookies) > 0 && !cookies[0].RPC {
			next[key] = append([]fingerprintCookie(nil), cookies...)
		}
	}
	return next
}

func (p *WorkerPool) getEntry(key string) *workerEntry {
	p.mu.Lock()
	defer p.mu.Unlock()
	entry, ok := p.entries[key]
	if !ok {
		entry = &workerEntry{}
		p.entries[key] = entry
	}
	return entry
}

func (p *WorkerPool) evictExpiredEntries(excludeKey string) {
	now := time.Now()
	p.mu.RLock()
	staleKeys := make([]string, 0, len(p.entries))
	staleEntries := make([]*workerEntry, 0, len(p.entries))
	for k, entry := range p.entries {
		if k == excludeKey {
			continue
		}
		staleKeys = append(staleKeys, k)
		staleEntries = append(staleEntries, entry)
	}
	p.mu.RUnlock()

	for i, entry := range staleEntries {
		if !entry.mu.TryLock() {
			continue
		}
		key := staleKeys[i]
		worker := entry.workerSnapshot()
		expired := (!entry.createdAt.IsZero() && now.Sub(entry.createdAt) >= maxWorkerAge) ||
			(worker == nil && !entry.lastUsed.IsZero() && now.Sub(entry.lastUsed) >= maxWorkerAge)
		if expired {
			if worker != nil {
				_ = worker.Close()
				entry.setWorker(nil)
			}
			entry.inputFingerprint = ""
			entry.inputCookies = nil
			p.mu.Lock()
			if p.entries[key] == entry && entry.workerSnapshot() == nil {
				delete(p.entries, key)
			}
			p.mu.Unlock()
		}
		entry.mu.Unlock()
	}
}

type workerLease struct {
	pool             *WorkerPool
	entry            *workerEntry
	worker           poolWorker
	poolState        string
	key              string
	options          camoufoxnative.Options
	inputState       aistudio.StorageState
	inputFingerprint cookieFingerprints
	releaseOnce      sync.Once
}

func (lease *workerLease) Release() {
	lease.releaseOnce.Do(func() { lease.entry.mu.Unlock() })
}

func mergeRecreatedState(current, fallback aistudio.StorageState, now time.Time) aistudio.StorageState {
	nowSec := float64(now.UnixNano()) / 1e9
	isValid := func(c aistudio.StateCookie) bool {
		return c.Value != "" && (c.Expires < 0 || c.Expires > nowSec)
	}
	merged := aistudio.StorageState{
		Cookies: make([]aistudio.StateCookie, 0, len(current.Cookies)+len(fallback.Cookies)),
		Origins: append([]aistudio.StorageOrigin(nil), current.Origins...),
	}
	if len(merged.Origins) == 0 && len(fallback.Origins) > 0 {
		merged.Origins = append([]aistudio.StorageOrigin(nil), fallback.Origins...)
	}
	indexByKey := make(map[cookieIdentity]int, len(current.Cookies))
	for _, c := range current.Cookies {
		if !isValid(c) {
			continue
		}
		key := cookieIdentity{
			Domain: strings.ToLower(strings.TrimPrefix(c.Domain, ".")),
			Path:   c.Path,
			Name:   c.Name,
		}
		indexByKey[key] = len(merged.Cookies)
		merged.Cookies = append(merged.Cookies, c)
	}
	for _, c := range fallback.Cookies {
		if !isValid(c) {
			continue
		}
		key := cookieIdentity{
			Domain: strings.ToLower(strings.TrimPrefix(c.Domain, ".")),
			Path:   c.Path,
			Name:   c.Name,
		}
		if _, exists := indexByKey[key]; !exists {
			indexByKey[key] = len(merged.Cookies)
			merged.Cookies = append(merged.Cookies, c)
		}
	}
	if len(merged.Cookies) == 0 {
		return fallback
	}
	return merged
}

func (lease *workerLease) Recreate(ctx context.Context) error {
	if lease.entry.workerSnapshot() != lease.worker {
		return fmt.Errorf("Worker 已被替换，拒绝陈旧的重建请求")
	}
	state := lease.inputState
	if current, err := lease.worker.BrowserStorageState(ctx); err == nil {
		state = mergeRecreatedState(current, lease.inputState, time.Now())
	}
	previousInputCookies := lease.entry.inputCookies
	worker, err := lease.pool.initializeWorker(ctx, lease.entry, lease.key, lease.options, state, lease.inputFingerprint)
	if err != nil {
		return err
	}
	lease.entry.inputCookies = retainUnsentCookieInputs(previousInputCookies, lease.inputFingerprint.cookies)
	lease.worker = worker
	lease.poolState = "cold"
	return nil
}

func (p *WorkerPool) initializeWorker(ctx context.Context, entry *workerEntry, key string, opts camoufoxnative.Options, state aistudio.StorageState, inputFingerprint cookieFingerprints) (poolWorker, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	entry.inputFingerprint = ""
	entry.inputCookies = nil
	entry.statePath = ""
	if previous := entry.workerSnapshot(); previous != nil {
		err := previous.Close()
		entry.setWorker(nil)
		if err != nil {
			return nil, fmt.Errorf("关闭旧 Worker 失败: %w", err)
		}
	}

	slog.Info("正在初始化 SpiderMonkey 159 WAA Worker", "account", key, "auth_user", opts.AuthUser, "model", opts.Model, "proxy", opts.Proxy != "")
	t0 := time.Now()
	worker, err := p.factory(ctx, key, opts, state)
	if err != nil {
		return nil, fmt.Errorf("初始化 SpiderMonkey WAA Worker 失败: %w", err)
	}
	if worker == nil {
		return nil, fmt.Errorf("初始化 SpiderMonkey WAA Worker 返回空实例")
	}
	slog.Info("SpiderMonkey 159 WAA Worker 初始化就绪", "account", key, "elapsed_ms", time.Since(t0).Milliseconds())
	entry.setWorker(worker)
	entry.inputFingerprint = inputFingerprint.input
	entry.inputCookies = retainUnsentCookieInputs(nil, inputFingerprint.cookies)
	entry.statePath = opts.StorageStatePath
	entry.authUser = opts.AuthUser
	entry.proxy = opts.Proxy
	entry.createdAt = time.Now()
	entry.lastUsed = time.Now()
	return worker, nil
}

func (p *WorkerPool) AcquireWorker(ctx context.Context, rawCookies string, authUser int, model string, proxyOverride string) (*workerLease, error) {
	state, err := aistudio.ParseCookieText(rawCookies)
	if err != nil {
		return nil, fmt.Errorf("解析 Cookie 失败: %w", err)
	}
	inputFingerprint, err := effectiveCookieFingerprint(state)
	if err != nil {
		return nil, fmt.Errorf("规范化 Cookie 失败: %w", err)
	}
	key := accountKeyFromState(state, authUser)
	p.evictExpiredEntries(key)
	entry := p.getEntry(key)
	entry.mu.Lock()
	if err := ctx.Err(); err != nil {
		entry.mu.Unlock()
		return nil, err
	}

	effectiveProxy := strings.TrimSpace(proxyOverride)
	if effectiveProxy == "" {
		effectiveProxy = p.proxy
	}
	cleanModel := strings.TrimPrefix(strings.TrimSpace(model), "models/")
	if cleanModel == "" {
		cleanModel = defaultModel
	}
	lease := &workerLease{
		pool: p, entry: entry, key: key, inputState: state, inputFingerprint: inputFingerprint,
		options: camoufoxnative.Options{
			StorageStatePath: filepath.Join(p.stateDir, key, "storage-state.json"),
			Model:            cleanModel, BootstrapPrompt: camoufoxnative.DefaultBootstrapPrompt,
			Locale: p.locale, Timezone: p.timezone, Proxy: effectiveProxy, AuthUser: authUser,
		},
	}
	if worker := entry.workerSnapshot(); worker != nil && entry.proxy == effectiveProxy {
		phase := worker.State().Phase
		if phase == aistudio.WorkerReady || phase == aistudio.WorkerBusy {
			if time.Since(entry.createdAt) >= maxWorkerAge {
				slog.Info(
					"热 Worker 已超过最大复用时长，回收后冷启动加载最新页面",
					"account", key,
					"age", time.Since(entry.createdAt).Truncate(time.Minute).String(),
					"max_age", maxWorkerAge.String(),
				)
			} else {
				reuse := entry.inputFingerprint == inputFingerprint.input
				if !reuse {
					if current, stateErr := worker.BrowserStorageState(ctx); stateErr == nil {
						currentFingerprint, fingerprintErr := effectiveCookieFingerprint(current)
						reuse = fingerprintErr == nil && cookieUpdatesMatchCurrent(inputFingerprint.cookies, entry.inputCookies, currentFingerprint.cookies, cookieMetadataExplicit(rawCookies))
					}
				}
				if reuse {
					entry.inputFingerprint = inputFingerprint.input
					entry.inputCookies = retainUnsentCookieInputs(entry.inputCookies, inputFingerprint.cookies)
					entry.lastUsed = time.Now()
					lease.worker, lease.poolState = worker, "hot"
					return lease, nil
				}
			}
		}
	}
	worker, err := p.initializeWorker(ctx, entry, key, lease.options, state, inputFingerprint)
	if err != nil {
		entry.mu.Unlock()
		return nil, err
	}
	lease.worker, lease.poolState = worker, "cold"
	return lease, nil
}
