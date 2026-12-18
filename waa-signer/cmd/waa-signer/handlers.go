package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/Mag1cFall/AIStudio2API/internal/aistudio"
)

type MintRequest struct {
	Cookies       string          `json:"cookies"`
	AuthUser      any             `json:"authUser"`
	G1Tier        string          `json:"g1Tier"`
	Model         string          `json:"model"`
	Prompt        string          `json:"prompt"`
	PagePrompt    *string         `json:"pagePrompt"`
	Digest        string          `json:"digest"`
	WireContents  json.RawMessage `json:"wireContents"`
	Proxy         string          `json:"proxy"`
	ForceRecreate bool            `json:"forceRecreate,omitempty"`
}

type SendRequest struct {
	Cookies        string            `json:"cookies"`
	AuthUser       any               `json:"authUser"`
	G1Tier         string            `json:"g1Tier"`
	Model          string            `json:"model"`
	URL            string            `json:"url"`
	Headers        map[string]string `json:"headers,omitempty"`
	Body           string            `json:"body"`
	ProofField     int               `json:"proofField"`
	Prompt         string            `json:"prompt"`
	PagePrompt     *string           `json:"pagePrompt"`
	Digest         string            `json:"digest"`
	WireContents   json.RawMessage   `json:"wireContents"`
	Proof          string            `json:"proof,omitempty"`
	FunctionResult string            `json:"functionResult,omitempty"`
	SubmitRounds   int               `json:"submitRounds,omitempty"`
	Rerun          bool              `json:"rerun,omitempty"`
	RerunRounds    int               `json:"rerunRounds,omitempty"`
	Stream         bool              `json:"stream"`
	Proxy          string            `json:"proxy,omitempty"`
	ForceRecreate  bool              `json:"forceRecreate,omitempty"`
	TimeoutMs      int               `json:"timeoutMs,omitempty"`
}

type CancelRequest struct {
	TargetID uint64 `json:"targetId"`
}

func parseAuthUser(val any) int {
	switch v := val.(type) {
	case float64:
		return int(v)
	case int:
		return v
	case string:
		n, err := strconv.Atoi(strings.TrimSpace(v))
		if err == nil && n >= 0 {
			return n
		}
	}
	return 0
}

func normalizeTierHeader(tier string) string {
	switch strings.ToUpper(strings.TrimSpace(tier)) {
	case "TIER1", "PRO":
		return "TIER1"
	case "TIER2", "ULTRA", "ULTRA_20X":
		return "TIER2"
	case "TIER0", "PLUS":
		return "TIER0"
	default:
		return ""
	}
}

func extractPromptsFromWire(wireContents json.RawMessage, fallbackPrompt string) (string, string) {
	bindingPrompt := fallbackPrompt
	if len(wireContents) == 0 {
		return bindingPrompt, bindingPrompt
	}

	var turns [][]json.RawMessage
	if err := json.Unmarshal(wireContents, &turns); err != nil || len(turns) == 0 {
		return bindingPrompt, bindingPrompt
	}

	var bindingParts []string
	var lastTurnTextParts []string

	for turnIdx, turn := range turns {
		if len(turn) == 0 {
			continue
		}
		var parts [][]json.RawMessage
		if err := json.Unmarshal(turn[0], &parts); err != nil {
			continue
		}
		isLastTurn := turnIdx == len(turns)-1
		for _, part := range parts {
			isThought := false
			if len(part) > 0 {
				var b0 bool
				if json.Unmarshal(part[0], &b0) == nil && b0 {
					isThought = true
				}
			}
			if len(part) > 10 {
				var b10 bool
				if json.Unmarshal(part[10], &b10) == nil && b10 {
					isThought = true
				}
			}
			if len(part) > 12 {
				var b12 bool
				var n12 int
				if (json.Unmarshal(part[12], &b12) == nil && b12) || (json.Unmarshal(part[12], &n12) == nil && n12 == 1) {
					isThought = true
				}
			}

			if len(part) > 1 && len(part[1]) > 0 && string(part[1]) != "null" {
				var textVal string
				if err := json.Unmarshal(part[1], &textVal); err == nil {
					bindingParts = append(bindingParts, textVal)
					if isLastTurn && !isThought && textVal != "" {
						lastTurnTextParts = append(lastTurnTextParts, textVal)
					}
					continue
				}
			}
			if len(part) > 2 && len(part[2]) > 0 && string(part[2]) != "null" {
				var inline []string
				if err := json.Unmarshal(part[2], &inline); err == nil && len(inline) >= 2 {
					bindingParts = append(bindingParts, inline[1])
					continue
				}
			}
			if len(part) > 5 && len(part[5]) > 0 && string(part[5]) != "null" {
				var fileData []string
				if err := json.Unmarshal(part[5], &fileData); err == nil && len(fileData) >= 1 {
					bindingParts = append(bindingParts, fileData[0])
					continue
				}
			}
			bindingParts = append(bindingParts, "")
		}
	}

	if bindingPrompt == "" && len(bindingParts) > 0 {
		bindingPrompt = strings.Join(bindingParts, " ")
	}
	pagePrompt := strings.Join(lastTurnTextParts, " ")
	return bindingPrompt, pagePrompt
}

func resolveBindingAndPagePrompts(wireContents json.RawMessage, prompt string, pagePromptOverride *string) (string, string) {
	if pagePromptOverride != nil && len(wireContents) == 0 {
		return prompt, *pagePromptOverride
	}
	bindingPrompt, pagePrompt := extractPromptsFromWire(wireContents, prompt)
	if pagePromptOverride != nil {
		pagePrompt = *pagePromptOverride
	}
	return bindingPrompt, pagePrompt
}

func buildSessionHeaders(ctx context.Context, worker poolWorker, protoHeaders http.Header, g1Tier string) map[string]string {
	out := make(map[string]string)
	for k, vals := range protoHeaders {
		if len(vals) > 0 && vals[0] != "" {
			out[http.CanonicalHeaderKey(k)] = vals[0]
		}
	}
	if tierVal := normalizeTierHeader(g1Tier); tierVal != "" {
		out["X-AIStudio-G1-Tier"] = tierVal
	}
	if state, err := worker.BrowserStorageState(ctx); err == nil {
		if auth, err := aistudio.NewSigner().Authorization(state); err == nil && auth != "" {
			out["Authorization"] = auth
		}
		if cookieHdr, err := state.CookieHeader(generateContentURL, time.Now()); err == nil && cookieHdr != "" {
			out["Cookie"] = cookieHdr
		}
	}
	return out
}

func mergeSendHeaders(ctx context.Context, worker poolWorker, protoHeaders http.Header, callerHeaders map[string]string, g1Tier string) http.Header {
	merged := make(http.Header, len(protoHeaders)+len(callerHeaders)+4)
	for k, vals := range protoHeaders {
		for _, v := range vals {
			merged.Add(k, v)
		}
	}
	for k, v := range callerHeaders {
		lower := strings.ToLower(strings.TrimSpace(k))
		if lower == "" || lower == "host" || lower == "content-length" || lower == "cookie" || lower == "authorization" {
			continue
		}
		merged.Set(k, v)
	}
	if tierVal := normalizeTierHeader(g1Tier); tierVal != "" {
		merged.Set("X-AIStudio-G1-Tier", tierVal)
	}
	if state, err := worker.BrowserStorageState(ctx); err == nil {
		if auth, err := aistudio.NewSigner().Authorization(state); err == nil && auth != "" {
			merged.Set("Authorization", auth)
		}
	}
	return merged
}

func flattenResponseHeaders(h http.Header) (map[string]string, []string) {
	flat := make(map[string]string, len(h))
	var setCookies []string
	for k, vals := range h {
		if len(vals) == 0 {
			continue
		}
		if strings.EqualFold(k, "Set-Cookie") {
			setCookies = append(setCookies, vals...)
			continue
		}
		flat[strings.ToLower(k)] = strings.Join(vals, ", ")
	}
	return flat, setCookies
}

type ipcRequest struct {
	ID     uint64          `json:"id"`
	Method string          `json:"method"`
	Params json.RawMessage `json:"params,omitempty"`
}

type ipcResponse struct {
	ID        uint64            `json:"id"`
	Event     string            `json:"event,omitempty"`
	OK        bool              `json:"ok"`
	Engine    string            `json:"engine,omitempty"`
	Workers   int               `json:"workers,omitempty"`
	Proof     string            `json:"proof,omitempty"`
	Digest    string            `json:"digest,omitempty"`
	PoolState string            `json:"poolState,omitempty"`
	Headers   map[string]string `json:"headers,omitempty"`
	SetCookie []string          `json:"setCookie,omitempty"`
	Status    int               `json:"status,omitempty"`
	Body      string            `json:"body,omitempty"`
	Data      string            `json:"data,omitempty"`
	Encoding  string            `json:"encoding,omitempty"`
	Error     string            `json:"error,omitempty"`
}

func handleMintProof(ctx context.Context, pool *WorkerPool, req MintRequest) ipcResponse {
	if strings.TrimSpace(req.Cookies) == "" {
		return ipcResponse{OK: false, Error: "cookies are required"}
	}

	authUser := parseAuthUser(req.AuthUser)
	bindingPrompt, pagePrompt := resolveBindingAndPagePrompts(req.WireContents, req.Prompt, req.PagePrompt)

	digest := strings.TrimSpace(req.Digest)
	if digest == "" {
		sum := sha256.Sum256([]byte(bindingPrompt))
		digest = hex.EncodeToString(sum[:])
	}

	reqCtx, cancel := context.WithTimeout(ctx, 90*time.Second)
	defer cancel()

	lease, err := pool.AcquireWorker(reqCtx, req.Cookies, authUser, req.Model, req.Proxy)
	if err != nil {
		slog.Warn("获取 WAA Worker 失败", "auth_user", authUser, "error", err)
		return ipcResponse{OK: false, Error: err.Error()}
	}
	defer lease.Release()

	worker, poolState := lease.worker, lease.poolState
	if req.ForceRecreate && poolState == "hot" {
		slog.Warn("收到 forceRecreate 请求，强制销毁热 Worker 并冷重建", "auth_user", authUser, "pool_state", poolState)
		if recreateErr := lease.Recreate(reqCtx); recreateErr != nil {
			slog.Warn("强制重建 WAA Worker 失败", "auth_user", authUser, "error", recreateErr)
			return ipcResponse{OK: false, Error: recreateErr.Error()}
		}
		worker, poolState = lease.worker, lease.poolState
	}

	t0 := time.Now()
	proof, protoHeaders, err := worker.ProofByDigest(reqCtx, digest, pagePrompt)
	if err != nil && reqCtx.Err() == nil && poolState == "hot" {
		slog.Warn("热 Worker 签名失败，正在重建 Worker 重试", "auth_user", authUser, "error", err)
		if err = lease.Recreate(reqCtx); err == nil {
			worker, poolState = lease.worker, lease.poolState
			proof, protoHeaders, err = worker.ProofByDigest(reqCtx, digest, pagePrompt)
		}
	}
	if err != nil {
		slog.Warn("生成 WAA Proof 失败", "auth_user", authUser, "error", err)
		return ipcResponse{OK: false, Error: err.Error()}
	}

	headers := buildSessionHeaders(reqCtx, worker, protoHeaders, req.G1Tier)
	lease.Release()
	slog.Info(
		"生成 WAA Proof 成功",
		"auth_user", authUser,
		"pool_state", poolState,
		"digest", digest[:min(8, len(digest))],
		"page_prompt_len", len(pagePrompt),
		"proof_len", len(proof),
		"elapsed_ms", time.Since(t0).Milliseconds(),
	)

	return ipcResponse{
		OK:        true,
		Proof:     proof,
		Digest:    digest,
		PoolState: poolState,
		Headers:   headers,
	}
}

func handleSendRPC(
	ctx context.Context,
	reqID uint64,
	pool *WorkerPool,
	req SendRequest,
	writeLine func(ipcResponse) error,
	registerCancel func(uint64, context.CancelFunc),
	unregisterCancel func(uint64),
) {
	fail := func(msg string) {
		if req.Stream {
			_ = writeLine(ipcResponse{ID: reqID, Event: "error", OK: false, Error: msg})
		} else {
			_ = writeLine(ipcResponse{ID: reqID, OK: false, Error: msg})
		}
	}

	if strings.TrimSpace(req.Cookies) == "" {
		fail("cookies are required")
		return
	}
	if strings.TrimSpace(req.URL) == "" {
		fail("url is required")
		return
	}

	authUser := parseAuthUser(req.AuthUser)
	bindingPrompt, pagePrompt := resolveBindingAndPagePrompts(req.WireContents, req.Prompt, req.PagePrompt)
	timeout := 15 * time.Minute
	if !req.Stream {
		timeout = 5 * time.Minute
	}
	if req.TimeoutMs > 0 {
		timeout = time.Duration(req.TimeoutMs) * time.Millisecond
	}

	reqCtx, cancel := context.WithTimeout(ctx, timeout)
	registerCancel(reqID, cancel)
	defer func() {
		unregisterCancel(reqID)
		cancel()
	}()

	prepCtx, prepCancel := context.WithTimeout(reqCtx, 90*time.Second)
	lease, err := pool.AcquireWorker(prepCtx, req.Cookies, authUser, req.Model, req.Proxy)
	if err != nil {
		prepCancel()
		fail(err.Error())
		return
	}
	defer lease.Release()

	worker, poolState := lease.worker, lease.poolState
	if req.ForceRecreate && poolState == "hot" {
		if recreateErr := lease.Recreate(prepCtx); recreateErr != nil {
			prepCancel()
			fail(recreateErr.Error())
			return
		}
		worker, poolState = lease.worker, lease.poolState
	}

	protReq := aistudio.ProtectedRequest{
		URL:            req.URL,
		Body:           []byte(req.Body),
		Prompt:         bindingPrompt,
		PagePrompt:     pagePrompt,
		ProofField:     req.ProofField,
		Proof:          req.Proof,
		Model:          req.Model,
		FunctionResult: req.FunctionResult,
		SubmitRounds:   req.SubmitRounds,
		Rerun:          req.Rerun,
		RerunRounds:    req.RerunRounds,
	}

	prepared, err := worker.Prepare(prepCtx, protReq)
	if err != nil && prepCtx.Err() == nil && poolState == "hot" && req.Proof == "" {
		slog.Warn("热 Worker 准备 rpc.send 失败，正在重建重试", "auth_user", authUser, "error", err)
		if recreateErr := lease.Recreate(prepCtx); recreateErr == nil {
			worker, poolState = lease.worker, lease.poolState
			prepared, err = worker.Prepare(prepCtx, protReq)
		}
	}
	prepCancel()
	if err != nil {
		fail(err.Error())
		return
	}

	sendReq := aistudio.ProtectedRequest{
		URL:        req.URL,
		Headers:    mergeSendHeaders(reqCtx, worker, prepared.Headers, req.Headers, req.G1Tier),
		Body:       prepared.Body,
		Prompt:     bindingPrompt,
		PagePrompt: prepared.PagePrompt,
		ProofField: req.ProofField,
		Proof:      prepared.Proof,
		Model:      req.Model,
	}

	resp, err := worker.SendProtected(reqCtx, sendReq)
	lease.Release()
	if err != nil {
		fail(err.Error())
		return
	}
	defer resp.Body.Close()

	flatHeaders, setCookies := flattenResponseHeaders(resp.Header)
	if !req.Stream {
		bodyBytes, readErr := io.ReadAll(io.LimitReader(resp.Body, maxUnaryBodyBytes+1))
		if readErr != nil {
			fail(readErr.Error())
			return
		}
		if len(bodyBytes) > maxUnaryBodyBytes {
			fail("unary response exceeded maxUnaryBodyBytes")
			return
		}
		_ = writeLine(ipcResponse{
			ID:        reqID,
			OK:        true,
			Status:    resp.StatusCode,
			Headers:   flatHeaders,
			SetCookie: setCookies,
			Body:      base64.StdEncoding.EncodeToString(bodyBytes),
			Proof:     resp.Proof,
			PoolState: poolState,
		})
		return
	}

	if err := writeLine(ipcResponse{
		ID:        reqID,
		Event:     "response",
		OK:        true,
		Status:    resp.StatusCode,
		Headers:   flatHeaders,
		SetCookie: setCookies,
		Proof:     resp.Proof,
		PoolState: poolState,
	}); err != nil {
		return
	}

	buf := make([]byte, streamReadBufBytes)
	for {
		n, readErr := resp.Body.Read(buf)
		if n > 0 {
			chunk := buf[:n]
			respChunk := ipcResponse{
				ID:    reqID,
				Event: "chunk",
				OK:    true,
			}
			if utf8.Valid(chunk) {
				respChunk.Data = string(chunk)
				respChunk.Encoding = "utf8"
			} else {
				respChunk.Data = base64.StdEncoding.EncodeToString(chunk)
				respChunk.Encoding = "base64"
			}
			if writeErr := writeLine(respChunk); writeErr != nil {
				return
			}
		}
		if readErr != nil {
			if errors.Is(readErr, io.EOF) {
				_ = writeLine(ipcResponse{ID: reqID, Event: "done", OK: true})
			} else {
				_ = writeLine(ipcResponse{ID: reqID, Event: "error", OK: false, Error: readErr.Error()})
			}
			return
		}
	}
}

func serveIPC(ctx context.Context, in io.Reader, out io.Writer, pool *WorkerPool) error {
	ipcCtx, cancel := context.WithCancel(ctx)
	defer cancel()

	var writeMu sync.Mutex
	writeLine := func(resp ipcResponse) error {
		payload, err := json.Marshal(resp)
		if err != nil {
			return err
		}
		payload = append(payload, '\n')
		writeMu.Lock()
		defer writeMu.Unlock()
		_, err = out.Write(payload)
		return err
	}

	var inflightMu sync.Mutex
	inflightCancels := make(map[uint64]context.CancelFunc)
	registerCancel := func(id uint64, cancelFn context.CancelFunc) {
		inflightMu.Lock()
		inflightCancels[id] = cancelFn
		inflightMu.Unlock()
	}
	unregisterCancel := func(id uint64) {
		inflightMu.Lock()
		delete(inflightCancels, id)
		inflightMu.Unlock()
	}
	cancelTarget := func(id uint64) bool {
		inflightMu.Lock()
		fn, ok := inflightCancels[id]
		inflightMu.Unlock()
		if ok && fn != nil {
			fn()
			return true
		}
		return false
	}

	if err := writeLine(ipcResponse{
		ID:     0,
		Event:  "ready",
		OK:     true,
		Engine: engineName,
	}); err != nil {
		return err
	}

	reader := bufio.NewReaderSize(in, 64*1024)
	var wg sync.WaitGroup

	for {
		line, err := reader.ReadBytes('\n')
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) > 0 {
			var req ipcRequest
			if unmarshalErr := json.Unmarshal(trimmed, &req); unmarshalErr != nil {
				_ = writeLine(ipcResponse{
					OK:    false,
					Error: "invalid IPC JSON request: " + unmarshalErr.Error(),
				})
			} else if req.Method == "shutdown" {
				_ = writeLine(ipcResponse{
					ID:     req.ID,
					OK:     true,
					Engine: engineName,
				})
				cancel()
				break
			} else {
				wg.Add(1)
				go func(r ipcRequest) {
					defer wg.Done()
					switch r.Method {
					case "health":
						if ipcCtx.Err() == nil {
							_ = writeLine(ipcResponse{
								ID:      r.ID,
								OK:      true,
								Engine:  engineName,
								Workers: pool.ActiveCount(),
							})
						}
					case "proof.mint":
						var mintReq MintRequest
						var resp ipcResponse
						if len(r.Params) == 0 {
							resp = ipcResponse{ID: r.ID, OK: false, Error: "params are required"}
						} else if paramErr := json.Unmarshal(r.Params, &mintReq); paramErr != nil {
							resp = ipcResponse{ID: r.ID, OK: false, Error: "invalid mint params: " + paramErr.Error()}
						} else {
							resp = handleMintProof(ipcCtx, pool, mintReq)
							resp.ID = r.ID
						}
						if ipcCtx.Err() == nil {
							_ = writeLine(resp)
						}
					case "rpc.send":
						var sendReq SendRequest
						if len(r.Params) == 0 {
							if ipcCtx.Err() == nil {
								_ = writeLine(ipcResponse{ID: r.ID, OK: false, Error: "params are required"})
							}
						} else if paramErr := json.Unmarshal(r.Params, &sendReq); paramErr != nil {
							if ipcCtx.Err() == nil {
								_ = writeLine(ipcResponse{ID: r.ID, OK: false, Error: "invalid send params: " + paramErr.Error()})
							}
						} else {
							handleSendRPC(ipcCtx, r.ID, pool, sendReq, writeLine, registerCancel, unregisterCancel)
						}
					case "rpc.cancel":
						var cancelReq CancelRequest
						if paramErr := json.Unmarshal(r.Params, &cancelReq); paramErr != nil {
							_ = writeLine(ipcResponse{ID: r.ID, OK: false, Error: "invalid cancel params: " + paramErr.Error()})
						} else {
							_ = writeLine(ipcResponse{ID: r.ID, OK: cancelTarget(cancelReq.TargetID)})
						}
					default:
						if ipcCtx.Err() == nil {
							_ = writeLine(ipcResponse{
								ID:    r.ID,
								OK:    false,
								Error: "unknown IPC method: " + r.Method,
							})
						}
					}
				}(req)
			}
		}

		if err != nil {
			if errors.Is(err, io.EOF) {
				break
			}
			return err
		}
	}

	done := make(chan struct{})
	go func() {
		wg.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
	}
	pool.CloseAll()
	return nil
}
