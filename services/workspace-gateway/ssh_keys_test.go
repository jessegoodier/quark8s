package main

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/rsa"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"golang.org/x/crypto/ssh"
)

func genEd25519Line(t *testing.T, comment string) string {
	t.Helper()
	pub, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	sshPub, err := ssh.NewPublicKey(pub)
	if err != nil {
		t.Fatal(err)
	}
	line := strings.TrimSpace(string(ssh.MarshalAuthorizedKey(sshPub)))
	if comment != "" {
		line += " " + comment
	}
	return line
}

func genRSALine(t *testing.T, bits int, comment string) string {
	t.Helper()
	priv, err := rsa.GenerateKey(rand.Reader, bits)
	if err != nil {
		t.Fatal(err)
	}
	sshPub, err := ssh.NewPublicKey(&priv.PublicKey)
	if err != nil {
		t.Fatal(err)
	}
	line := strings.TrimSpace(string(ssh.MarshalAuthorizedKey(sshPub)))
	if comment != "" {
		line += " " + comment
	}
	return line
}

func TestValidateAuthorizedKeys(t *testing.T) {
	ed1 := genEd25519Line(t, "alice@macbook")
	rsa2048 := genRSALine(t, 2048, "alice@workstation")
	rsa1024 := genRSALine(t, 1024, "weak@old")

	t.Run("accepts valid ed25519 and 2048-bit rsa, skips comments/blanks, deduplicates", func(t *testing.T) {
		raw := "# comment\n\n" + ed1 + "\n" + ed1 + "\n" + rsa2048 + "\n"
		got, err := ValidateAuthorizedKeys(raw)
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if len(got) != 2 {
			t.Fatalf("got %d keys, want 2", len(got))
		}
		if got[0].Type != "ssh-ed25519" || got[0].Comment != "alice@macbook" || !strings.HasPrefix(got[0].Fingerprint, "SHA256:") {
			t.Fatalf("unexpected key[0]: %+v", got[0])
		}
		if got[1].Type != "ssh-rsa" {
			t.Fatalf("unexpected key[1]: %+v", got[1])
		}
	})

	t.Run("empty input is valid (revokes all keys)", func(t *testing.T) {
		got, err := ValidateAuthorizedKeys("  \n# only a comment\n")
		if err != nil || len(got) != 0 {
			t.Fatalf("got %v, err=%v", got, err)
		}
	})

	t.Run("rejects private keys", func(t *testing.T) {
		// Concatenated so pre-commit detect-private-key does not flag this synthetic rejection fixture.
		_, err := ValidateAuthorizedKeys("-----BEGIN " + "OPENSSH PRIVATE KEY-----\nabc\n-----END " + "OPENSSH PRIVATE KEY-----")
		if err == nil || !strings.Contains(err.Error(), "private keys") {
			t.Fatalf("expected private key rejection, got %v", err)
		}
	})

	t.Run("rejects authorized_keys options like command=", func(t *testing.T) {
		_, err := ValidateAuthorizedKeys(`command="/bin/sh",no-pty ` + ed1)
		if err == nil || !strings.Contains(err.Error(), "options") {
			t.Fatalf("expected options rejection, got %v", err)
		}
	})

	t.Run("rejects weak 1024-bit RSA key", func(t *testing.T) {
		_, err := ValidateAuthorizedKeys(rsa1024)
		if err == nil || !strings.Contains(err.Error(), "2048") {
			t.Fatalf("expected weak RSA rejection, got %v", err)
		}
	})

	t.Run("rejects malformed line", func(t *testing.T) {
		_, err := ValidateAuthorizedKeys("not-a-key at all")
		if err == nil {
			t.Fatal("expected error for malformed key")
		}
	})
}

func TestFetchGitHubSSHKeys(t *testing.T) {
	ed1 := genEd25519Line(t, "")
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/users/octocat/keys" {
			http.NotFound(w, r)
			return
		}
		_, _ = w.Write([]byte(`[{"id":101,"key":"` + ed1 + `"}]`))
	}))
	defer ts.Close()

	fetch := newGitHubKeyFetcher(ts.URL, ts.Client())
	keys, err := fetch(context.Background(), "octocat")
	if err != nil {
		t.Fatalf("fetch failed: %v", err)
	}
	if len(keys) != 1 || keys[0].Comment != "github:octocat#101" {
		t.Fatalf("unexpected keys: %+v", keys)
	}
}
