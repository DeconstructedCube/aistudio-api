package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"sort"
	"strings"
	"time"

	"github.com/Mag1cFall/AIStudio2API/internal/aistudio"
)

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

func matchesCurrentCredentials(input, previous, current []fingerprintCookie, explicitMetadata bool) bool {
	if len(input) != len(current) {
		return false
	}
	for index, cookie := range input {
		active := current[index]
		if cookie.Name != active.Name || cookie.Domain != active.Domain || cookie.Path != active.Path {
			return false
		}
		if cookie.Value != active.Value && !aistudio.RotatingCookieNames[cookie.Name] {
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
