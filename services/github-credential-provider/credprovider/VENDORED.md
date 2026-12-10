Copied verbatim from Substrate v1.0.0 (`b34fbee`), `api/credprovider/v1/` (Apache-2.0, headers kept): the proto and
its generated Go (protoc-gen-go v1.36.11, protoc v4.25.3). Vendored so this service needs only grpc + protobuf, not
the whole `go.ate.dev/substrate` module. Unchanged through v1.0.1; `scripts/substrate-bump.py` stops a Substrate bump that changes any of these files
(their upstream sha256 is in k8s/substrate/release.json), so re-copy them then.
