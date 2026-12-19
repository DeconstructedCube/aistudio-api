package aistudio

import (
	stdhttp "net/http"
	"slices"
	"sort"
	"strings"

	fhttp "github.com/Mag1cFall/fhttp"
	"github.com/Mag1cFall/fhttp/http2"
)

// firefoxStreamPriority 返回 Firefox 按请求目的地与 Priority 头为 HEADERS 帧写入的优先级
// Weight 为帧中的权重字节，实际权重为它加 1
func firefoxStreamPriority(header fhttp.Header) http2.PriorityParam {
	priority, destination := header.Get("Priority"), header.Get("Sec-Fetch-Dest")
	switch {
	case destination == "document" || priority == "u=0" || priority == "u=1":
		return http2.PriorityParam{Weight: 41}
	case destination == "font":
		return http2.PriorityParam{Weight: 31}
	case destination == "image" && priority == "u=4, i":
		return http2.PriorityParam{Weight: 12}
	case destination == "image" && priority != "u=6":
		return http2.PriorityParam{Weight: 11}
	case destination != "image" && priority == "u=6":
		return http2.PriorityParam{Weight: 1}
	}
	return http2.PriorityParam{Weight: 21}
}

// firefoxRequestHeaderOrder 是 Firefox 159 发出官网页面请求的请求头顺序
var firefoxRequestHeaderOrder = []string{
	"user-agent",
	"accept",
	"accept-language",
	"accept-encoding",
	"access-control-request-method",
	"access-control-request-headers",
	"referer",
	"sec-purpose",
	"x-aistudio-g1-tier",
	"x-aistudio-visit-id",
	"x-goog-ext-519733851-bin",
	"x-goog-api-key",
	"x-goog-authuser",
	"authorization",
	"content-encoding",
	"content-type",
	"x-user-agent",
	"content-length",
	"origin",
	"sec-fetch-storage-access",
	"cookie",
	"upgrade-insecure-requests",
	"sec-fetch-dest",
	"sec-fetch-mode",
	"sec-fetch-site",
	"sec-fetch-user",
	"if-modified-since",
	"if-none-match",
	"priority",
	"te",
}

// waaHost 是官网 Waa/Create 的主机，其页面脚本先写 authorization 再写 x-goog-authuser
const waaHost = "waa-pa.clients6.google.com"

// clearcutHost 是官网 clearcut 上报的主机，2712 上报脚本同样先写 authorization 再写 x-goog-authuser
const clearcutHost = "play.google.com"

// gapiRequestHeaderOrder 是 Firefox 159 发出官网页面 gapi 请求（Drive discovery 与上传）的请求头顺序
var gapiRequestHeaderOrder = []string{
	"user-agent",
	"accept",
	"accept-language",
	"accept-encoding",
	"access-control-request-method",
	"access-control-request-headers",
	"referer",
	"content-type",
	"x-javascript-user-agent",
	"x-requested-with",
	"x-goog-encode-response-if-executable",
	"x-goog-authuser",
	"authorization",
	"x-clientdetails",
	"content-length",
	"origin",
	"sec-fetch-storage-access",
	"cookie",
	"sec-fetch-dest",
	"sec-fetch-mode",
	"sec-fetch-site",
	"priority",
	"te",
}

// uploadStartHeaderOrder 是 Firefox 159 发出官网 /_/upload 可续传上传 start 请求的请求头顺序
var uploadStartHeaderOrder = []string{
	"user-agent",
	"accept",
	"accept-language",
	"accept-encoding",
	"referer",
	"x-goog-authuser",
	"x-goog-hash",
	"x-goog-upload-header-content-length",
	"x-goog-upload-header-content-type",
	"x-goog-upload-protocol",
	"x-goog-upload-command",
	"content-type",
	"content-length",
	"origin",
	"cookie",
	"sec-fetch-dest",
	"sec-fetch-mode",
	"sec-fetch-site",
	"te",
}

// uploadFinalizeHeaderOrder 是 Firefox 159 发出官网 /_/upload 上传 finalize 请求的请求头顺序
var uploadFinalizeHeaderOrder = []string{
	"user-agent",
	"accept",
	"accept-language",
	"accept-encoding",
	"referer",
	"x-goog-authuser",
	"content-type",
	"x-goog-hash",
	"x-goog-upload-command",
	"x-goog-upload-offset",
	"content-length",
	"origin",
	"cookie",
	"sec-fetch-dest",
	"sec-fetch-mode",
	"sec-fetch-site",
	"te",
}

// noStoreFetchHeaderOrder 是 Firefox 159 以 fetch cache:"no-store" 发出请求的头顺序（带 Pragma/Cache-Control）
// 无正文的 POST 在 orderedHeaderNames 中将 content-length 移到 te 之前
var noStoreFetchHeaderOrder = []string{
	"user-agent",
	"accept",
	"accept-language",
	"accept-encoding",
	"content-type",
	"referer",
	"content-length",
	"origin",
	"sec-fetch-storage-access",
	"cookie",
	"sec-fetch-dest",
	"sec-fetch-mode",
	"sec-fetch-site",
	"priority",
	"pragma",
	"cache-control",
	"te",
}

// rotateCookiesHeaderOrder 是 Firefox 159 在 RotateCookiesPage iframe 发 POST /RotateCookies 的头顺序
// 带 Pragma 与 Cache-Control，且 referer 位于 content-type 之前
var rotateCookiesHeaderOrder = []string{
	"user-agent",
	"accept",
	"accept-language",
	"accept-encoding",
	"referer",
	"content-type",
	"content-length",
	"origin",
	"cookie",
	"sec-fetch-dest",
	"sec-fetch-mode",
	"sec-fetch-site",
	"priority",
	"pragma",
	"cache-control",
	"te",
}

// gapiHosts 是官网页面 gapi 请求的主机
var gapiHosts = map[string]bool{"clients6.google.com": true, "content.googleapis.com": true}

// feedbackHost 是页面 HaTS 问卷代理 iframe 与问卷请求的主机
const feedbackHost = "feedback-pa.clients6.google.com"

// feedbackRequestHeaderOrder 是 Firefox 159 载入问卷代理 iframe 并从中发出问卷请求的请求头顺序
var feedbackRequestHeaderOrder = []string{
	"user-agent",
	"accept",
	"accept-language",
	"accept-encoding",
	"x-clientdetails",
	"authorization",
	"x-goog-authuser",
	"x-requested-with",
	"x-javascript-user-agent",
	"x-goog-api-key",
	"content-type",
	"x-origin",
	"x-referer",
	"x-goog-encode-response-if-executable",
	"content-length",
	"origin",
	"referer",
	"cookie",
	"upgrade-insecure-requests",
	"sec-fetch-dest",
	"sec-fetch-mode",
	"sec-fetch-site",
	"priority",
	"te",
}

// browserManagedHeaders 是浏览器自行附加、不进入 CORS 预检 access-control-request-headers 的请求头
var browserManagedHeaders = map[string]struct{}{
	"user-agent": {}, "accept": {}, "accept-language": {}, "accept-encoding": {}, "referer": {}, "origin": {}, "cookie": {},
	"content-length": {}, "host": {}, "upgrade-insecure-requests": {}, "sec-fetch-dest": {}, "sec-fetch-mode": {}, "sec-fetch-site": {},
	"sec-fetch-user": {}, "sec-fetch-storage-access": {}, "priority": {}, "te": {},
}

func standardHeader(source fhttp.Header) stdhttp.Header {
	result := make(stdhttp.Header, len(source))
	for name, values := range source {
		result[name] = append([]string(nil), values...)
	}
	return result
}

// corsRequestHeaders 返回需写入预检 access-control-request-headers 的小写非安全请求头名（按字母排序）
// text/plain、multipart/form-data、application/x-www-form-urlencoded 的 content-type 视为安全头
func corsRequestHeaders(headers stdhttp.Header) []string {
	names := make([]string, 0, len(headers))
	for name, values := range headers {
		name = strings.ToLower(name)
		if _, managed := browserManagedHeaders[name]; managed {
			continue
		}
		if name == "content-type" {
			essence, _, _ := strings.Cut(values[0], ";")
			switch strings.ToLower(strings.TrimSpace(essence)) {
			case "text/plain", "multipart/form-data", "application/x-www-form-urlencoded":
				continue
			}
		}
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}

// requestHeaderOrder 返回目标主机的请求头顺序，waaHost 与 clearcutHost 将 authorization 置于 x-goog-authuser 之前
func requestHeaderOrder(host string) []string {
	if gapiHosts[host] {
		return gapiRequestHeaderOrder
	}
	if host == feedbackHost {
		return feedbackRequestHeaderOrder
	}
	if host != waaHost && host != clearcutHost {
		return firefoxRequestHeaderOrder
	}
	order := slices.Clone(firefoxRequestHeaderOrder)
	authUser, authorization := slices.Index(order, "x-goog-authuser"), slices.Index(order, "authorization")
	order[authUser], order[authorization] = order[authorization], order[authUser]
	return order
}

// orderedHeaderNames 返回按 Firefox 159 顺序排列的全部请求头名，顺序表外按字母序排在末尾
// 上传 start/finalize 与带 Pragma 的请求使用对应专用顺序表；跨源字体将 origin 排在 referer 之前
func orderedHeaderNames(headers fhttp.Header, host string) []string {
	order := requestHeaderOrder(host)
	switch headers.Get("X-Goog-Upload-Command") {
	case "start":
		order = uploadStartHeaderOrder
	case "upload, finalize":
		order = uploadFinalizeHeaderOrder
	}
	if headers.Get("Pragma") != "" {
		if host == "accounts.google.com" {
			order = rotateCookiesHeaderOrder
		} else {
			order = noStoreFetchHeaderOrder
			if headers.Get("Content-Type") == "" {
				order = slices.DeleteFunc(slices.Clone(order), func(name string) bool { return name == "content-length" })
				if idx := slices.Index(order, "te"); idx >= 0 {
					order = slices.Insert(order, idx, "content-length")
				} else {
					order = append(order, "content-length")
				}
			}
		}
	}
	if headers.Get("Sec-Fetch-Dest") == "font" && !strings.HasPrefix(headers.Get("Referer"), headers.Get("Origin")+"/") {
		order = slices.DeleteFunc(slices.Clone(order), func(name string) bool { return name == "origin" })
		if idx := slices.Index(order, "referer"); idx >= 0 {
			order = slices.Insert(order, idx, "origin")
		} else {
			order = append(order, "origin")
		}
	}
	seen := make(map[string]struct{}, len(order))
	for _, name := range order {
		seen[name] = struct{}{}
	}
	remaining := make([]string, 0, len(headers))
	for name := range headers {
		name = strings.ToLower(name)
		if _, ok := seen[name]; ok || name == strings.ToLower(fhttp.HeaderOrderKey) {
			continue
		}
		remaining = append(remaining, name)
	}
	sort.Strings(remaining)
	return append(slices.Clone(order), remaining...)
}
