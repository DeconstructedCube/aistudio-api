package aistudio

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/Mag1cFall/AIStudio2API/internal/camoufoxnative"
	"github.com/Mag1cFall/AIStudio2API/internal/waa"
)

func (runtime *goWAARuntime) runProof(ctx context.Context, markRunning bool, fn func(*waa.Runtime) (string, error)) (string, error) {
	if _, err := runtime.ensureVM(ctx, false); err != nil {
		return "", err
	}
	runtime.vmMu.Lock()
	defer runtime.vmMu.Unlock()
	if runtime.closed || runtime.vm == nil {
		return "", errors.New("SpiderMonkey WAA runtime 已关闭")
	}
	vm := runtime.vm
	proof, err := fn(vm)
	if err != nil {
		return "", err
	}
	if !strings.HasPrefix(proof, "!") {
		return "", errors.New("fresh WAA proof 前缀无效")
	}
	if markRunning {
		runtime.running = vm
	}
	return proof, nil
}

func (runtime *goWAARuntime) Proof(ctx context.Context, digest string, prompt string) (string, error) {
	return runtime.runProof(ctx, false, func(vm *waa.Runtime) (string, error) {
		if err := vm.Activate(ctx); err != nil {
			return "", err
		}
		proof, err := vm.Proof(ctx, digest, prompt)
		if err != nil {
			return "", fmt.Errorf("生成 fresh WAA proof: %w", err)
		}
		return proof, nil
	})
}

func (runtime *goWAARuntime) RunProof(ctx context.Context, digest string, prompt string) (string, error) {
	return runtime.runProof(ctx, true, func(vm *waa.Runtime) (string, error) {
		proof, err := vm.RunProof(ctx, digest, prompt)
		if err != nil {
			return "", fmt.Errorf("生成 fresh WAA proof: %w", err)
		}
		return proof, nil
	})
}

func (runtime *goWAARuntime) SubmitProof(ctx context.Context, digest string, result string, rounds int) (string, error) {
	return runtime.runProof(ctx, true, func(vm *waa.Runtime) (string, error) {
		proof, err := vm.SubmitProof(ctx, digest, result, rounds)
		if err != nil {
			return "", fmt.Errorf("生成 fresh WAA proof: %w", err)
		}
		return proof, nil
	})
}

func (runtime *goWAARuntime) RerunProof(ctx context.Context, digest string, rounds int) (string, error) {
	return runtime.runProof(ctx, true, func(vm *waa.Runtime) (string, error) {
		proof, err := vm.RerunProof(ctx, digest, rounds)
		if err != nil {
			return "", fmt.Errorf("生成 fresh WAA proof: %w", err)
		}
		return proof, nil
	})
}

func (runtime *goWAARuntime) ProtocolHeaders(ctx context.Context) (http.Header, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return runtime.headers.Clone(), nil
}

func (runtime *goWAARuntime) PageCatalog() camoufoxnative.PageCatalog {
	return runtime.pageCatalog
}

type runningBody struct {
	io.ReadCloser
	vm   *waa.Runtime
	once sync.Once
}

func (body *runningBody) Read(p []byte) (int, error) {
	n, err := body.ReadCloser.Read(p)
	if n > 0 && body.vm != nil {
		body.vm.Streamed()
	}
	return n, err
}

func (body *runningBody) Close() error {
	body.once.Do(func() {
		if body.vm != nil {
			go body.vm.Replaced(context.Background())
		}
	})
	return body.ReadCloser.Close()
}

func (runtime *goWAARuntime) SendProtected(ctx context.Context, rawURL string, headers http.Header, body []byte) (*camoufoxnative.ProtectedResponse, error) {
	request := headers.Clone()
	request.Set("Accept", "*/*")
	request.Set("Referer", aiStudioOrigin+"/")
	request.Set("Origin", aiStudioOrigin)
	request.Set("Sec-Fetch-Dest", "empty")
	request.Set("Sec-Fetch-Mode", "cors")
	request.Set("Sec-Fetch-Site", "same-site")
	request.Del("Cookie")

	var running *waa.Runtime
	if strings.HasSuffix(rawURL, "/GenerateContent") {
		runtime.vmMu.Lock()
		running, runtime.running = runtime.running, nil
		runtime.vmMu.Unlock()
	}

	if followUp, ok := camoufoxnative.FollowUpFrom(ctx); ok {
		companion := request.Clone()
		companion.Del("Priority")
		var timer *time.Timer
		runtime.vmMu.Lock()
		if !runtime.closed {
			timer = time.AfterFunc(followUp.Delay, func() {
				runtime.vmMu.Lock()
				if runtime.closed {
					runtime.vmMu.Unlock()
					return
				}
				bgBase := runtime.lifecycleCtx
				if bgBase == nil {
					bgBase = context.Background()
				}
				delete(runtime.followUpTimers, timer)
				runtime.vmMu.Unlock()
				if ctx.Err() != nil {
					return
				}
				bgCtx, cancel := context.WithTimeout(bgBase, 30*time.Second)
				defer cancel()
				runtime.drain(runtime.do(bgCtx, http.MethodPost, followUp.URL, followUp.Body, companion))
			})
			if runtime.followUpTimers == nil {
				runtime.followUpTimers = make(map[*time.Timer]struct{})
			}
			runtime.followUpTimers[timer] = struct{}{}
		}
		runtime.vmMu.Unlock()
	}

	sendCtx := ctx
	if onSent := camoufoxnative.ProtectedSent(ctx); onSent != nil {
		sendCtx = withRequestWroteHeaders(sendCtx, onSent)
	}
	response, err := runtime.do(sendCtx, http.MethodPost, rawURL, body, request)
	if err != nil {
		return nil, err
	}
	if running == nil {
		return &camoufoxnative.ProtectedResponse{StatusCode: response.StatusCode, Header: response.Header, Body: response.Body}, nil
	}
	go running.Replaced(context.Background())
	return &camoufoxnative.ProtectedResponse{
		StatusCode: response.StatusCode,
		Header:     response.Header,
		Body:       &runningBody{ReadCloser: response.Body, vm: running},
	}, nil
}
