package aistudio

import (
	"context"
	"crypto/x509"
	"encoding/binary"
	"fmt"
	"net"
	"net/http/httptrace"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/Mag1cFall/AIStudio2API/internal/proxydial"
	"github.com/Mag1cFall/fhttp/http2"
	tls "github.com/bogdanfinn/utls"
	"github.com/bogdanfinn/utls/dicttls"
)

// connectionTimingKey 是请求 context 中记录该请求自己建立连接各阶段时刻的 *connectionTiming
type connectionTimingKey struct{}

// connectionTiming 记录单次请求自行建连各阶段时刻，复用连接时 dialed 为 false
// mu 保护由 httptrace 回调写入的时刻字段；dialed 在拨号前设置
type connectionTiming struct {
	mu     sync.Mutex
	dialed bool
	// dnsStart 与 dnsDone 是解析目标主机或代理主机的起止时刻，地址为 IP 时为零值
	dnsStart, dnsDone time.Time
	// connectStart 与 connectDone 是与目标主机或代理建立 TCP 连接的起止时刻
	connectStart, connectDone time.Time
	// tunneled 是 HTTP 代理返回 CONNECT 应答的时刻，直连与 SOCKS5 代理时为零值
	tunneled time.Time
}

// dialer 返回记录各阶段时刻的拨号器，tunnel 表示经 HTTP 代理的 CONNECT 隧道，timing 为 nil 时原样返回
func (timing *connectionTiming) dialer(dialer proxydial.ContextDialer, tunnel bool) proxydial.ContextDialer {
	if timing == nil {
		return dialer
	}
	return tracedDialer{ContextDialer: dialer, timing: timing, tunnel: tunnel}
}

func (timing *connectionTiming) mark(at *time.Time) {
	timing.mu.Lock()
	*at = time.Now()
	timing.mu.Unlock()
}

// tracedDialer 以 httptrace 记下拨号的 DNS 与 TCP 起止时刻，经 HTTP 代理时记下 CONNECT 应答时刻
type tracedDialer struct {
	proxydial.ContextDialer
	timing *connectionTiming
	tunnel bool
}

func (dialer tracedDialer) DialContext(ctx context.Context, network, address string) (net.Conn, error) {
	timing := dialer.timing
	ctx = httptrace.WithClientTrace(ctx, &httptrace.ClientTrace{
		DNSStart:     func(httptrace.DNSStartInfo) { timing.mark(&timing.dnsStart) },
		DNSDone:      func(httptrace.DNSDoneInfo) { timing.mark(&timing.dnsDone) },
		ConnectStart: func(string, string) { timing.mark(&timing.connectStart) },
		ConnectDone:  func(string, string, error) { timing.mark(&timing.connectDone) },
	})
	conn, err := dialer.ContextDialer.DialContext(ctx, network, address)
	if err == nil && dialer.tunnel {
		timing.mark(&timing.tunneled)
	}
	return conn, err
}

// firefoxSessionsPerPeer 对应 network.ssl_tokens_cache_records_per_entry，每 peer 最多保存票据张数
const firefoxSessionsPerPeer = 10

// firefoxSessionPeer 是 Firefox 区分 TLS 会话票据的 peer：主机与连接是否匿名
type firefoxSessionPeer struct {
	host      string
	anonymous bool
}

// compactSession 以扁平字节保存 TLS 会话票据与序列化状态，证书链段经 internSessionCerts 进程内共享
type compactSession struct {
	ticket []byte
	prefix []byte
	certs  string
	suffix []byte
}

// splitSessionCerts 按 utls SessionState.Bytes 格式切分前缀、证书与已验证链段、尾部，解析失败时返回 ok=false
func splitSessionCerts(raw []byte) (prefix []byte, certs string, suffix []byte, ok bool) {
	if len(raw) < 13+1 {
		return nil, "", nil, false
	}
	pos := 13
	secretLen := int(raw[pos])
	pos += 1 + secretLen
	if pos+3 > len(raw) {
		return nil, "", nil, false
	}
	extraLen := int(raw[pos])<<16 | int(raw[pos+1])<<8 | int(raw[pos+2])
	pos += 3 + extraLen
	if pos+2 > len(raw) {
		return nil, "", nil, false
	}
	pos += 2
	certStart := pos
	if pos+3 > len(raw) {
		return nil, "", nil, false
	}
	certListLen := int(raw[pos])<<16 | int(raw[pos+1])<<8 | int(raw[pos+2])
	pos += 3 + certListLen
	if pos+3 > len(raw) {
		return nil, "", nil, false
	}
	chainListLen := int(raw[pos])<<16 | int(raw[pos+1])<<8 | int(raw[pos+2])
	pos += 3 + chainListLen
	if pos > len(raw) || pos <= certStart {
		return nil, "", nil, false
	}
	tailStart := pos
	prefix = make([]byte, certStart)
	copy(prefix, raw[:certStart])
	suffix = make([]byte, len(raw)-tailStart)
	copy(suffix, raw[tailStart:])
	return prefix, internSessionCerts(raw[certStart:tailStart]), suffix, true
}

// bytes 把去重保存的 compactSession 还原为与 utls SessionState.Bytes 逐字节一致的编码
func (entry compactSession) bytes() []byte {
	if len(entry.certs) == 0 && len(entry.suffix) == 0 {
		return entry.prefix
	}
	out := make([]byte, len(entry.prefix)+len(entry.certs)+len(entry.suffix))
	n := copy(out, entry.prefix)
	n += copy(out[n:], entry.certs)
	copy(out[n:], entry.suffix)
	return out
}

// pskLength 直接按序列化字节判断票据是否仍可用于 TLS 1.3 恢复并返回 pre_shared_key 扩展字节长度
func (entry compactSession) pskLength() int {
	if len(entry.prefix) < 5 {
		return 0
	}
	tail := entry.suffix
	if len(tail) < 12 {
		if len(entry.certs) == 0 && len(entry.prefix) >= 12 {
			tail = entry.prefix
		} else {
			return 0
		}
	}
	if binary.BigEndian.Uint16(entry.prefix) != tls.VersionTLS13 || time.Now().After(time.Unix(int64(binary.BigEndian.Uint64(tail[len(tail)-12:])), 0)) {
		return 0
	}
	binder := 32
	if binary.BigEndian.Uint16(entry.prefix[3:]) == tls.TLS_AES_256_GCM_SHA384 {
		binder = 48
	}
	return 2 + 2 + len(entry.ticket) + 4 + 2 + 1 + binder
}

// firefoxSessionCache 按 peer 保存服务器下发的 TLS 会话票据（FIFO、单次使用），mu 保护 compact
type firefoxSessionCache struct {
	mu      sync.Mutex
	compact map[firefoxSessionPeer][]compactSession
	tunnel  bool
	rootCAs *x509.CertPool
}

// take 取出 peer 最早收到且仍能用于 TLS 1.3 恢复的票据与恢复时 pre_shared_key 扩展的长度，途经的不可用票据一并丢弃
func (cache *firefoxSessionCache) take(peer firefoxSessionPeer) (*tls.ClientSessionState, int) {
	cache.mu.Lock()
	defer cache.mu.Unlock()
	for len(cache.compact[peer]) > 0 {
		entry := cache.compact[peer][0]
		cache.compact[peer] = cache.compact[peer][1:]
		psk := entry.pskLength()
		if psk <= 0 {
			continue
		}
		state, err := tls.ParseSessionState(entry.bytes())
		if err != nil {
			continue
		}
		session, err := tls.NewResumptionState(entry.ticket, state)
		if err != nil {
			continue
		}
		return session, psk
	}
	return nil, 0
}

// nssGREASEECHPayload 按内层基础长度 inner 与 psk 长度计算 GREASE ECH 密文长度（不含 AEAD 标签，单位字节）
func nssGREASEECHPayload(inner int, psk int) uint16 {
	if psk > 0 {
		inner += 4 + psk
	}
	return uint16(inner + 31 - (inner-1)%32)
}

// put 把服务器下发的票据以去重扁平字节存到 peer 名下，已满时丢弃最早收到的一张
func (cache *firefoxSessionCache) put(peer firefoxSessionPeer, session *tls.ClientSessionState) {
	ticket, state, err := session.ResumptionState()
	if err != nil || state == nil {
		return
	}
	encoded, err := state.Bytes()
	if err != nil || len(encoded) == 0 {
		return
	}
	var entry compactSession
	if prefix, certs, suffix, ok := splitSessionCerts(encoded); ok {
		entry = compactSession{ticket: ticket, prefix: prefix, certs: certs, suffix: suffix}
	} else {
		entry = compactSession{ticket: ticket, prefix: encoded}
	}
	cache.mu.Lock()
	if cache.compact == nil {
		cache.compact = map[firefoxSessionPeer][]compactSession{}
	}
	list := append(cache.compact[peer], entry)
	if len(list) > firefoxSessionsPerPeer {
		list = list[1:]
	}
	cache.compact[peer] = list
	cache.mu.Unlock()
}

// handshakeSessions 是一次握手所用的会话缓存
type handshakeSessions struct {
	cache   *firefoxSessionCache
	peer    firefoxSessionPeer
	session *tls.ClientSessionState
}

func (sessions handshakeSessions) Get(string) (*tls.ClientSessionState, bool) {
	return sessions.session, sessions.session != nil
}

func (sessions handshakeSessions) Put(_ string, session *tls.ClientSessionState) {
	if session != nil {
		sessions.cache.put(sessions.peer, session)
	}
}

var (
	rootCAsOnce sync.Once
	rootCAsPool *x509.CertPool
)

func loadRootCAs() *x509.CertPool {
	rootCAsOnce.Do(func() {
		pool, err := x509.SystemCertPool()
		if err != nil || pool == nil {
			pool = x509.NewCertPool()
		}
		candidates := []string{
			strings.TrimSpace(os.Getenv("SSL_CERT_FILE")),
			"/etc/ssl/certs/ca-certificates.crt",
			"/etc/ssl/cert.pem",
		}
		if prefix := strings.TrimSpace(os.Getenv("PREFIX")); prefix != "" {
			candidates = append(candidates, filepath.Join(prefix, "etc", "tls", "cert.pem"))
		}
		for _, cand := range candidates {
			if cand == "" {
				continue
			}
			if pemBytes, readErr := os.ReadFile(cand); readErr == nil && len(pemBytes) > 0 {
				pool.AppendCertsFromPEM(pemBytes)
			}
		}
		rootCAsPool = pool
	})
	return rootCAsPool
}

// dialBrowserTLS 以 Firefox 159 ClientHello 建立 TLS 连接并要求协商 HTTP/2，握手另设 30 s 超时
func dialBrowserTLS(ctx context.Context, dialer proxydial.ContextDialer, sessions *firefoxSessionCache, address string, anonymous bool) (net.Conn, error) {
	host, _, _ := net.SplitHostPort(address)
	peer := firefoxSessionPeer{host: host, anonymous: anonymous}
	var session *tls.ClientSessionState
	var psk int
	if !sessions.tunnel {
		session, psk = sessions.take(peer)
	}
	raw, err := dialer.DialContext(ctx, "tcp", address)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		_ = raw.Close()
		return nil, err
	}
	if sessions.tunnel {
		session, psk = sessions.take(peer)
	}
	connection := tls.UClient(raw, &tls.Config{ServerName: host, RootCAs: sessions.rootCAs, OmitEmptyPsk: true, ClientSessionCache: handshakeSessions{sessions, peer, session}}, firefox159ClientHello(psk), false, false, false)
	handshakeCtx, cancel := context.WithTimeout(ctx, firefoxTLSHandshakeTimeout)
	defer cancel()
	if err := connection.HandshakeContext(handshakeCtx); err != nil {
		_ = connection.Close()
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, err
	}
	if protocol := connection.ConnectionState().NegotiatedProtocol; protocol != http2.NextProtoTLS {
		_ = connection.Close()
		return nil, fmt.Errorf("%s 未协商 HTTP/2，实际协议为 %q", address, protocol)
	}
	connection.HandshakeState = tls.PubClientHandshakeState{}
	connection.Extensions = nil
	return connection.Conn, nil
}

// firefox159ClientHello 返回 Firefox 159 的 TLS ClientHello
func firefox159ClientHello(psk int) tls.ClientHelloID {
	return tls.ClientHelloID{
		Client:  "Firefox",
		Version: "159",
		SpecFactory: func() (tls.ClientHelloSpec, error) {
			extensions := []tls.TLSExtension{
				&tls.SNIExtension{},
				&tls.ExtendedMasterSecretExtension{},
				&tls.RenegotiationInfoExtension{Renegotiation: tls.RenegotiateOnceAsClient},
				&tls.SupportedCurvesExtension{Curves: []tls.CurveID{
					tls.X25519MLKEM768,
					tls.X25519,
					tls.CurveP256,
					tls.CurveP384,
					tls.CurveP521,
				}},
				&tls.SupportedPointsExtension{SupportedPoints: []byte{tls.PointFormatUncompressed}},
			}
			if psk == 0 {
				extensions = append(extensions, &tls.SessionTicketExtension{})
			}
			extensions = append(extensions,
				&tls.ALPNExtension{AlpnProtocols: []string{"h2", "http/1.1"}},
				&tls.StatusRequestExtension{},
				&tls.DelegatedCredentialsExtension{SupportedSignatureAlgorithms: []tls.SignatureScheme{
					tls.ECDSAWithP256AndSHA256,
					tls.ECDSAWithP384AndSHA384,
					tls.ECDSAWithP521AndSHA512,
					tls.ECDSAWithSHA1,
				}},
				&tls.SCTExtension{},
				&tls.KeyShareExtension{KeyShares: []tls.KeyShare{
					{Group: tls.X25519MLKEM768},
					{Group: tls.X25519},
					{Group: tls.CurveP256},
				}},
				&tls.SupportedVersionsExtension{Versions: []uint16{tls.VersionTLS13, tls.VersionTLS12}},
				&tls.SignatureAlgorithmsExtension{SupportedSignatureAlgorithms: []tls.SignatureScheme{
					tls.ECDSAWithP256AndSHA256,
					tls.ECDSAWithP384AndSHA384,
					tls.ECDSAWithP521AndSHA512,
					tls.PSSWithSHA256,
					tls.PSSWithSHA384,
					tls.PSSWithSHA512,
					tls.PKCS1WithSHA256,
					tls.PKCS1WithSHA384,
					tls.PKCS1WithSHA512,
					tls.ECDSAWithSHA1,
					tls.PKCS1WithSHA1,
				}},
				&tls.PSKKeyExchangeModesExtension{Modes: []uint8{tls.PskModeDHE}},
				&tls.FakeRecordSizeLimitExtension{Limit: 0x4001},
				&tls.UtlsCompressCertExtension{Algorithms: []tls.CertCompressionAlgo{
					tls.CertCompressionZlib,
					tls.CertCompressionBrotli,
					tls.CertCompressionZstd,
				}},
				&tls.GREASEEncryptedClientHelloExtension{
					CandidateCipherSuites: []tls.HPKESymmetricCipherSuite{
						{KdfId: dicttls.HKDF_SHA256, AeadId: dicttls.AEAD_AES_128_GCM},
						{KdfId: dicttls.HKDF_SHA256, AeadId: dicttls.AEAD_CHACHA20_POLY1305},
					},
					CandidatePayloadLens: []uint16{nssGREASEECHPayload(nssTLSGREASEECHInner, psk)},
				},
			)
			if psk > 0 {
				extensions = append(extensions, &tls.UtlsPreSharedKeyExtension{})
			}
			return tls.ClientHelloSpec{
				CipherSuites: []uint16{
					tls.TLS_AES_128_GCM_SHA256,
					tls.TLS_CHACHA20_POLY1305_SHA256,
					tls.TLS_AES_256_GCM_SHA384,
					tls.TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256,
					tls.TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256,
					tls.TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305_SHA256,
					tls.TLS_ECDHE_RSA_WITH_CHACHA20_POLY1305_SHA256,
					tls.TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384,
					tls.TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384,
					tls.TLS_ECDHE_RSA_WITH_AES_128_CBC_SHA,
					tls.TLS_ECDHE_RSA_WITH_AES_256_CBC_SHA,
					tls.TLS_RSA_WITH_AES_128_GCM_SHA256,
					tls.TLS_RSA_WITH_AES_256_GCM_SHA384,
					tls.TLS_RSA_WITH_AES_128_CBC_SHA,
					tls.TLS_RSA_WITH_AES_256_CBC_SHA,
				},
				CompressionMethods: []byte{tls.CompressionNone},
				Extensions:         extensions,
			}, nil
		},
	}
}
