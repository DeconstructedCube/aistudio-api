package aistudio

import (
	"context"
	"fmt"
	"io"
	"net"
	stdhttp "net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/Mag1cFall/AIStudio2API/internal/proxydial"
	fhttp "github.com/Mag1cFall/fhttp"
	"github.com/Mag1cFall/fhttp/http2"
	fhttptrace "github.com/Mag1cFall/fhttp/httptrace"
	"golang.org/x/sync/singleflight"
)

const (
	// firefoxPingThreshold 是 Firefox network.http.http2.ping-threshold，连接持续未收到帧达到该时长时发送 PING
	firefoxPingThreshold = 58 * time.Second
	// firefoxPingTimeout 是 Firefox network.http.http2.ping-timeout，PING 超过该时长未应答时关闭连接
	firefoxPingTimeout = 8 * time.Second
	// nssTLSGREASEECHInner 是 NSS 为 TCP ClientHello GREASE ECH 估算的内层 ClientHello 基础字节长度
	nssTLSGREASEECHInner = 217
	// firefoxConnectionTimeout 是 Firefox network.http.connection-timeout，直连 TCP 拨号在系统未先放弃时的上限
	firefoxConnectionTimeout = 90 * time.Second
	// firefoxTLSHandshakeTimeout 是 Firefox network.http.tls-handshake-timeout
	firefoxTLSHandshakeTimeout = 30 * time.Second
	// browserIdleConnTimeout 是 Firefox network.http.http2.timeout，空闲 HTTP/2 连接保留该时长后关闭
	browserIdleConnTimeout = 170 * time.Second
	// firefoxInitialStreamID 是 Firefox 在每条 HTTP/2 连接上首个请求流的 ID
	firefoxInitialStreamID = 3
	// firefoxConnectionWindowUpdate 是 Firefox 在 SETTINGS 后把连接接收窗口开到 12 MiB 的 WINDOW_UPDATE 增量
	firefoxConnectionWindowUpdate = 12517377
	// firefoxStreamWindowUpdate 是 Firefox 在每个请求流 HEADERS 后把流接收窗口开到 12 MiB 的 WINDOW_UPDATE 增量
	firefoxStreamWindowUpdate = 12451840
	// firefoxWindowUpdateThreshold 是 Firefox 累计未确认字节达到后才归还接收窗口的阈值
	firefoxWindowUpdateThreshold = 4 << 20
	// firefoxMaxPersistentConns 对应 network.http.max-persistent-connections-per-server
	firefoxMaxPersistentConns = 6
)

// firefoxDirectDialer 是直连拨号器，按 Firefox network.http.connection-timeout 设置 90 秒上限
var firefoxDirectDialer = &net.Dialer{Timeout: firefoxConnectionTimeout}

// firefoxHTTP2Settings 是 Firefox 159 在每条 HTTP/2 连接开头发送的 SETTINGS
var firefoxHTTP2Settings = map[http2.SettingID]uint32{
	http2.SettingHeaderTableSize:   65536,
	http2.SettingEnablePush:        0,
	http2.SettingInitialWindowSize: 131072,
	http2.SettingMaxFrameSize:      16384,
}

// firefoxHTTP2SettingsOrder 是 firefoxHTTP2Settings 在 SETTINGS 帧中的顺序
var firefoxHTTP2SettingsOrder = []http2.SettingID{
	http2.SettingHeaderTableSize,
	http2.SettingEnablePush,
	http2.SettingInitialWindowSize,
	http2.SettingMaxFrameSize,
}

// firefoxPseudoHeaderOrder 是 Firefox 请求 HEADERS 帧的伪头顺序
var firefoxPseudoHeaderOrder = []string{":method", ":path", ":authority", ":scheme"}

// browserRoundTripper 以 Firefox 159 网络形状执行 HTTP/2 请求并管理 CORS 预检缓存
type browserRoundTripper struct {
	transport    *http2.Transport
	pool         *firefoxConnPool
	mu           sync.Mutex
	preflights   map[string]preflightGrant
	gapiPreflights singleflight.Group
}

// prewarmDual 同时在后台预拨目标主机的匿名连接（供 CORS OPTIONS）与凭据连接（供后续请求）
func (transport *browserRoundTripper) prewarmDual(address string) {
	transport.pool.speculate(address, requestClass{anonymous: true})
	transport.pool.speculate(address, requestClass{anonymous: false})
}

// preflightGrant 是一个 URL 的 CORS 预检缓存
type preflightGrant struct {
	methods map[string]time.Time
	headers map[string]time.Time
}

func (grant preflightGrant) allows(method string, headers []string, now time.Time) bool {
	if method != stdhttp.MethodGet && method != stdhttp.MethodPost && !now.Before(grant.methods[method]) {
		return false
	}
	for _, name := range headers {
		if !now.Before(grant.headers[name]) {
			return false
		}
	}
	return true
}

type browserResponseBody struct {
	body    io.ReadCloser
	source  *fhttp.Response
	trailer stdhttp.Header
}

// newBrowserRoundTripper 创建 Firefox 159 网络形状的 HTTP/2 传输
func newBrowserRoundTripper(proxyURL string) (stdhttp.RoundTripper, error) {
	proxyURL = strings.TrimSpace(proxyURL)
	var proxyDialer proxydial.ContextDialer = firefoxDirectDialer
	sessions := &firefoxSessionCache{compact: map[firefoxSessionPeer][]compactSession{}, rootCAs: loadRootCAs()}
	if proxyURL != "" {
		parsed, err := url.Parse(proxyURL)
		if err != nil || parsed.Hostname() == "" {
			return nil, fmt.Errorf("代理 URL 无效")
		}
		switch strings.ToLower(parsed.Scheme) {
		case "http", "https":
			sessions.tunnel = true
		case "socks5":
		default:
			return nil, fmt.Errorf("代理协议必须是 http、https 或 socks5")
		}
		proxyDialer, err = proxydial.Dialer(parsed)
		if err != nil {
			return nil, err
		}
	}
	pool := &firefoxConnPool{
		dial: func(ctx context.Context, address string, anonymous bool, timing *connectionTiming) (net.Conn, error) {
			proxyDialer := timing.dialer(proxyDialer, sessions.tunnel)
			return dialBrowserTLS(ctx, proxyDialer, sessions, address, anonymous)
		},
		conns:       map[string][]*http2.ClientConn{},
		experienced: map[*http2.ClientConn]bool{},
		dialing:     map[string]int{},
		added:       make(chan struct{}),
	}
	pool.transport = &http2.Transport{
		ConnPool:                   pool,
		ConnectionFlow:             firefoxConnectionWindowUpdate,
		IdleConnTimeout:            browserIdleConnTimeout,
		InitialStreamID:            firefoxInitialStreamID,
		PingTimeout:                firefoxPingTimeout,
		PseudoHeaderOrder:          firefoxPseudoHeaderOrder,
		PushHandler:                &http2.DefaultPushHandler{},
		ReadIdleTimeout:            firefoxPingThreshold,
		Settings:                   firefoxHTTP2Settings,
		SettingsOrder:              firefoxHTTP2SettingsOrder,
		StrictMaxConcurrentStreams: true,
		StreamWindowUpdate:         firefoxStreamWindowUpdate,
		WindowUpdateThreshold:      firefoxWindowUpdateThreshold,
	}
	return &browserRoundTripper{preflights: map[string]preflightGrant{}, transport: pool.transport, pool: pool}, nil
}

type requestWroteHeadersKey struct{}
type beforeActualRequestKey struct{}

// withRequestWroteHeaders 在主请求（不含 CORS 预检）的 HTTP/2 请求头写入连接后回调 onWrote
func withRequestWroteHeaders(ctx context.Context, onWrote func()) context.Context {
	if onWrote == nil {
		return ctx
	}
	return context.WithValue(ctx, requestWroteHeadersKey{}, onWrote)
}

// withBeforeActualRequest 在主请求的 CORS 预检完成之后、发出主请求之前调用 wait
func withBeforeActualRequest(ctx context.Context, wait func(context.Context)) context.Context {
	if wait == nil {
		return ctx
	}
	return context.WithValue(ctx, beforeActualRequestKey{}, wait)
}

// RoundTrip 按缓存先发 CORS 预检再发送主请求，匿名类别经不带凭据的连接发送
func (transport *browserRoundTripper) RoundTrip(request *stdhttp.Request) (*stdhttp.Response, error) {
	err := transport.ensurePreflight(request)
	if err == nil {
		if wait, ok := request.Context().Value(beforeActualRequestKey{}).(func(context.Context)); ok {
			wait(request.Context())
			err = request.Context().Err()
		}
	}
	var upstream *fhttp.Request
	if err == nil {
		upstreamCtx := request.Context()
		if onWrote, ok := upstreamCtx.Value(requestWroteHeadersKey{}).(func()); ok {
			upstreamCtx = fhttptrace.WithClientTrace(upstreamCtx, &fhttptrace.ClientTrace{WroteHeaders: onWrote})
		}
		upstream, err = fhttp.NewRequestWithContext(upstreamCtx, request.Method, request.URL.String(), request.Body)
	}
	if err != nil {
		if request.Body != nil {
			_ = request.Body.Close()
		}
		return nil, err
	}
	upstream.Host = request.Host
	upstream.ContentLength = request.ContentLength
	upstream.GetBody = request.GetBody
	if request.Body == stdhttp.NoBody {
		upstream.Body = fhttp.NoBody
		upstream.GetBody = func() (io.ReadCloser, error) { return fhttp.NoBody, nil }
	}
	upstream.Header = make(fhttp.Header, len(request.Header)+2)
	for name, values := range request.Header {
		upstream.Header[name] = append([]string(nil), values...)
	}
	upstream.Header.Set("Te", "trailers")
	upstream.Header[fhttp.HeaderOrderKey] = orderedHeaderNames(upstream.Header, request.URL.Host)
	response, err := transport.roundTrip(upstream, requestClassOf(request.Context()).anonymous)
	if err != nil {
		if !gapiHosts[request.URL.Hostname()] || request.Context().Err() == nil {
			transport.mu.Lock()
			delete(transport.preflights, preflightKey(request))
			transport.mu.Unlock()
		}
		return nil, err
	}
	responseTrailer := standardHeader(response.Trailer)
	responseRequest := new(stdhttp.Request)
	*responseRequest = *request
	responseRequest.Body = nil
	return &stdhttp.Response{
		Status:           response.Status,
		StatusCode:       response.StatusCode,
		Proto:            response.Proto,
		ProtoMajor:       response.ProtoMajor,
		ProtoMinor:       response.ProtoMinor,
		Header:           standardHeader(response.Header),
		Body:             &browserResponseBody{body: response.Body, source: response, trailer: responseTrailer},
		ContentLength:    response.ContentLength,
		TransferEncoding: append([]string(nil), response.TransferEncoding...),
		Close:            response.Close,
		Uncompressed:     response.Uncompressed,
		Trailer:          responseTrailer,
		Request:          responseRequest,
	}, nil
}

func (transport *browserRoundTripper) roundTrip(request *fhttp.Request, anonymous bool) (*fhttp.Response, error) {
	ctx := withRequestClass(request.Context(), requestClass{anonymous: anonymous})
	request = request.WithContext(http2.WithHeaderPriority(ctx, firefoxStreamPriority(request.Header)))
	type result struct {
		response *fhttp.Response
		err      error
	}
	done := make(chan result, 1)
	go func() {
		response, err := transport.transport.RoundTrip(request)
		done <- result{response, err}
	}()
	select {
	case value := <-done:
		if value.err != nil && request.Context().Err() != nil {
			return nil, request.Context().Err()
		}
		return value.response, value.err
	case <-request.Context().Done():
		go func() {
			if value := <-done; value.response != nil {
				_ = value.response.Body.Close()
			}
		}()
		return nil, request.Context().Err()
	}
}

func (body *browserResponseBody) Read(buffer []byte) (int, error) {
	read, err := body.body.Read(buffer)
	if err == io.EOF {
		body.syncTrailer()
	}
	return read, err
}

func (body *browserResponseBody) Close() error {
	err := body.body.Close()
	body.syncTrailer()
	return err
}

func (body *browserResponseBody) syncTrailer() {
	clear(body.trailer)
	for name, values := range body.source.Trailer {
		body.trailer[name] = append([]string(nil), values...)
	}
}

func (transport *browserRoundTripper) CloseIdleConnections() {
	transport.pool.shutdown()
}

func preflightKey(request *stdhttp.Request) string {
	if requestClassOf(request.Context()).anonymous {
		return "anonymous " + request.URL.String()
	}
	return request.URL.String()
}

func (transport *browserRoundTripper) ensurePreflight(request *stdhttp.Request) error {
	origin, err := url.Parse(request.Header.Get("Origin"))
	if request.Method == stdhttp.MethodOptions || request.Header.Get("Sec-Fetch-Mode") == "no-cors" || err != nil || origin.Host == "" || origin.Host == request.URL.Host {
		return nil
	}
	unsafe := corsRequestHeaders(request.Header)
	if len(unsafe) == 0 && (request.Method == stdhttp.MethodGet || request.Method == stdhttp.MethodHead || request.Method == stdhttp.MethodPost) {
		return nil
	}
	class := requestClassOf(request.Context())
	key := preflightKey(request)
	transport.mu.Lock()
	cached := transport.preflights[key].allows(request.Method, unsafe, time.Now())
	transport.mu.Unlock()
	if cached {
		return nil
	}
	if !gapiHosts[request.URL.Hostname()] {
		return transport.sendPreflight(request.Context(), request, key, class, unsafe)
	}
	flightKey := key + "|" + request.Method + "|" + strings.Join(unsafe, ",")
	ch := transport.gapiPreflights.DoChan(flightKey, func() (any, error) {
		transport.mu.Lock()
		hit := transport.preflights[key].allows(request.Method, unsafe, time.Now())
		transport.mu.Unlock()
		if hit {
			return nil, nil
		}
		pfCtx, cancel := context.WithTimeout(context.WithoutCancel(request.Context()), 30*time.Second)
		defer cancel()
		return nil, transport.sendPreflight(pfCtx, request, key, class, unsafe)
	})
	select {
	case result := <-ch:
		return result.Err
	case <-request.Context().Done():
		return fmt.Errorf("CORS 预检: %w", request.Context().Err())
	}
}

func (transport *browserRoundTripper) sendPreflight(ctx context.Context, request *stdhttp.Request, key string, class requestClass, unsafe []string) error {
	target := request.URL.String()
	if !class.anonymous {
		port := request.URL.Port()
		if port == "" {
			port = "443"
		}
		transport.pool.speculate(net.JoinHostPort(request.URL.Hostname(), port), class)
	}
	preflight, err := fhttp.NewRequestWithContext(ctx, stdhttp.MethodOptions, target, nil)
	if err != nil {
		return err
	}
	preflight.Header = make(fhttp.Header, 14)
	for _, name := range []string{"User-Agent", "Accept-Language", "Accept-Encoding", "Referer", "Origin", "Sec-Fetch-Storage-Access", "Sec-Fetch-Dest", "Sec-Fetch-Mode", "Sec-Fetch-Site"} {
		if value := request.Header.Get(name); value != "" {
			preflight.Header.Set(name, value)
		}
	}
	preflight.Header.Set("Accept", "*/*")
	preflight.Header.Set("Access-Control-Request-Method", request.Method)
	preflight.Header.Set("Access-Control-Request-Headers", strings.Join(unsafe, ","))
	preflight.Header.Set("Priority", "u=4")
	preflight.Header.Set("Te", "trailers")
	preflight.Header[fhttp.HeaderOrderKey] = orderedHeaderNames(preflight.Header, request.URL.Host)
	response, err := transport.roundTrip(preflight, true)
	if err != nil {
		return fmt.Errorf("CORS 预检: %w", err)
	}
	_, _ = io.ReadAll(response.Body)
	_ = response.Body.Close()
	if response.StatusCode < 200 || response.StatusCode > 299 {
		return fmt.Errorf("CORS 预检返回 HTTP %d", response.StatusCode)
	}
	maxAge := 5 * time.Second
	if seconds, err := strconv.Atoi(response.Header.Get("Access-Control-Max-Age")); err == nil {
		maxAge = min(time.Duration(seconds)*time.Second, 24*time.Hour)
	}
	expiry := time.Now().Add(maxAge)
	transport.mu.Lock()
	grant := transport.preflights[key]
	if grant.headers == nil {
		grant = preflightGrant{methods: map[string]time.Time{}, headers: map[string]time.Time{}}
		transport.preflights[key] = grant
	}
	for _, method := range strings.Split(response.Header.Get("Access-Control-Allow-Methods"), ",") {
		grant.methods[strings.TrimSpace(method)] = expiry
	}
	for _, name := range strings.Split(response.Header.Get("Access-Control-Allow-Headers"), ",") {
		grant.headers[strings.ToLower(strings.TrimSpace(name))] = expiry
	}
	transport.mu.Unlock()
	return nil
}
