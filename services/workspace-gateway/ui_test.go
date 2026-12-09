package main

import (
	"strings"
	"testing"

	"rsc.io/qr"
)

func TestQRSVG(t *testing.T) {
	const link = "https://jane-doe.t4.example/example?code=abc_12"
	c, _ := qr.Encode(link, qr.M)
	svg := string(qrSVG(link))
	if n := strings.Count(svg, "h1v1h-1z"); !strings.HasPrefix(svg, "<svg") || strings.Contains(svg, "token") || n == 0 || n >= c.Size*c.Size {
		t.Fatalf("modules %d of %d: %.200s", n, c.Size*c.Size, svg)
	}
}
