package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"strconv"
	"sync"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
	"github.com/aws/aws-sdk-go-v2/service/kms"
)

// Users table item USER#<id>, GitHub attributes. Keep in sync with services/workspace-gateway/github.go, which writes
// the first version on connect. Other attributes (daily_limit_usd, ...) belong to bedrock-finops-proxy: UpdateItem only.
//
//	github_ct          B  KMS ciphertext of {"access_token","refresh_token"}, context {purpose, user}
//	github_access_exp  N  unix seconds        github_refresh_exp N  unix seconds
//	github_ver         N  bumped on every token write      github_lease_until N  refresh lease (unix seconds)
//	github_status      S  "ok" | "reauth_required"         github_login S, github_updated N (unix seconds)
//	bob_ct             B  KMS ciphertext of the user's Bob API key, context {purpose: bob-api-key, user}
//	kiro_ct            B  KMS ciphertext of the user's Kiro API key, context {purpose: kiro-api-key, user}
//	openrouter_ct      B  KMS ciphertext of the user's OpenRouter API key, context {purpose: openrouter-api-key, user}
//	anthropic_ct       B  KMS ciphertext of the user's Anthropic API key, context {purpose: anthropic-api-key, user}
//	openai_ct          B  KMS ciphertext of the user's OpenAI API key, context {purpose: openai-api-key, user}
//	                      (all written by services/workspace-gateway/apikeys.go; same KMS key; decrypt only here)
const (
	tokenPurpose     = "github-user-token" //nolint:gosec // KMS encryption-context label, not a credential
	appConfigPK      = "META#github-app"
	appConfigPurpose = "github-app-config"
)

// apiKeyKind names an API key's attribute and the KMS encryption-context purpose that seals it. The purpose keeps the
// kinds apart: a ciphertext copied from one attribute to another does not decrypt. Same as workspace-gateway's.
type apiKeyKind struct {
	attr    string // USER# attribute <attr>_ct
	purpose string
}

var (
	bobAPIKey        = apiKeyKind{attr: "bob", purpose: "bob-api-key"}
	kiroAPIKey       = apiKeyKind{attr: "kiro", purpose: "kiro-api-key"}
	openrouterAPIKey = apiKeyKind{attr: "openrouter", purpose: "openrouter-api-key"}
	anthropicAPIKey  = apiKeyKind{attr: "anthropic", purpose: "anthropic-api-key"}
	openaiAPIKey     = apiKeyKind{attr: "openai", purpose: "openai-api-key"}
)

var errNoAPIKey = errors.New("no api key saved")

type kmsAPI interface {
	Encrypt(context.Context, *kms.EncryptInput, ...func(*kms.Options)) (*kms.EncryptOutput, error)
	Decrypt(context.Context, *kms.DecryptInput, ...func(*kms.Options)) (*kms.DecryptOutput, error)
}

type ddbAPI interface {
	GetItem(context.Context, *dynamodb.GetItemInput, ...func(*dynamodb.Options)) (*dynamodb.GetItemOutput, error)
	UpdateItem(context.Context, *dynamodb.UpdateItemInput, ...func(*dynamodb.Options)) (*dynamodb.UpdateItemOutput, error)
}

type sealedPair struct {
	Access  string `json:"access_token"`
	Refresh string `json:"refresh_token"`
}

// sealer encrypts a token pair under the KMS key. The encryption context binds a ciphertext to its user, so a blob
// copied into another user's item does not decrypt.
type sealer struct {
	kms   kmsAPI
	keyID string
}

func encContext(user string) map[string]string {
	return map[string]string{"purpose": tokenPurpose, "user": user}
}

func (s *sealer) seal(ctx context.Context, user, access, refresh string) ([]byte, error) {
	pt, _ := json.Marshal(sealedPair{access, refresh}) //nolint:gosec // marshaling token pair specifically to encrypt with KMS
	out, err := s.kms.Encrypt(ctx, &kms.EncryptInput{KeyId: &s.keyID, Plaintext: pt, EncryptionContext: encContext(user)})
	if err != nil {
		return nil, err
	}
	return out.CiphertextBlob, nil
}

func (s *sealer) open(ctx context.Context, user string, ct []byte) (sealedPair, error) {
	out, err := s.kms.Decrypt(ctx, &kms.DecryptInput{KeyId: &s.keyID, CiphertextBlob: ct, EncryptionContext: encContext(user)})
	if err != nil {
		return sealedPair{}, err
	}
	var p sealedPair
	if err := json.Unmarshal(out.Plaintext, &p); err != nil || p.Access == "" {
		return sealedPair{}, errors.New("sealed github token is malformed")
	}
	return p, nil
}

type awsStore struct {
	ddb   ddbAPI
	seal  *sealer
	table string

	mu    sync.Mutex
	plain map[string]cachedPair // user -> last decrypted pair, so a request costs a GetItem but no KMS call
	keys  map[string]cachedPair // "<attr>#<user>" -> last decrypted API key (in pair.Access)
	appCT []byte                // last decrypted META#github-app client_secret_ct
	appPT string
}

type cachedPair struct {
	ct   []byte
	pair sealedPair
}

func key(user string) map[string]types.AttributeValue {
	return map[string]types.AttributeValue{"pk": &types.AttributeValueMemberS{Value: "USER#" + user}}
}

func num(v int64) types.AttributeValue {
	return &types.AttributeValueMemberN{Value: strconv.FormatInt(v, 10)}
}

func getNum(item map[string]types.AttributeValue, k string) int64 {
	if v, ok := item[k].(*types.AttributeValueMemberN); ok {
		n, _ := strconv.ParseInt(v.Value, 10, 64)
		return n
	}
	return 0
}

func (a *awsStore) Get(ctx context.Context, user string) (*record, error) {
	out, err := a.ddb.GetItem(ctx, &dynamodb.GetItemInput{
		TableName: &a.table, Key: key(user), ConsistentRead: aws.Bool(true),
		ProjectionExpression: aws.String("github_ct, github_access_exp, github_refresh_exp, github_ver, github_lease_until, github_status"),
	})
	if err != nil {
		return nil, err
	}
	ctAttr, ok := out.Item["github_ct"].(*types.AttributeValueMemberB)
	if !ok {
		return nil, nil
	}
	pair, err := a.decrypt(ctx, user, ctAttr.Value)
	if err != nil {
		return nil, err
	}
	st, _ := out.Item["github_status"].(*types.AttributeValueMemberS)
	return &record{
		Version: getNum(out.Item, "github_ver"), Access: pair.Access, Refresh: pair.Refresh,
		AccessExp:  time.Unix(getNum(out.Item, "github_access_exp"), 0),
		RefreshExp: time.Unix(getNum(out.Item, "github_refresh_exp"), 0),
		LeaseUntil: time.Unix(getNum(out.Item, "github_lease_until"), 0),
		Reauth:     st != nil && st.Value == "reauth_required",
	}, nil
}

func (a *awsStore) decrypt(ctx context.Context, user string, ct []byte) (sealedPair, error) {
	a.mu.Lock()
	c, ok := a.plain[user]
	a.mu.Unlock()
	if ok && bytes.Equal(c.ct, ct) {
		return c.pair, nil
	}
	p, err := a.seal.open(ctx, user, ct)
	if err != nil {
		return sealedPair{}, err
	}
	a.mu.Lock()
	a.plain[user] = cachedPair{ct: bytes.Clone(ct), pair: p}
	a.mu.Unlock()
	return p, nil
}

// conditional runs an UpdateItem and reports false (not an error) when its condition fails.
func (a *awsStore) conditional(ctx context.Context, in *dynamodb.UpdateItemInput) (bool, error) {
	in.TableName = &a.table
	_, err := a.ddb.UpdateItem(ctx, in)
	var cf *types.ConditionalCheckFailedException
	if errors.As(err, &cf) {
		return false, nil
	}
	return err == nil, err
}

func (a *awsStore) Lease(ctx context.Context, user string, version int64, until, now time.Time) (bool, error) {
	return a.conditional(ctx, &dynamodb.UpdateItemInput{
		Key:                 key(user),
		UpdateExpression:    aws.String("SET github_lease_until = :until"),
		ConditionExpression: aws.String("github_ver = :v AND (attribute_not_exists(github_lease_until) OR github_lease_until < :now)"),
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":until": num(until.Unix()), ":v": num(version), ":now": num(now.Unix()),
		},
	})
}

func (a *awsStore) SaveRefreshed(ctx context.Context, user string, version int64, r record) (bool, error) {
	ct, err := a.seal.seal(ctx, user, r.Access, r.Refresh)
	if err != nil {
		return false, err
	}
	return a.conditional(ctx, &dynamodb.UpdateItemInput{
		Key: key(user),
		UpdateExpression: aws.String("SET github_ct = :ct, github_access_exp = :ae, github_refresh_exp = :re, " +
			"github_ver = :next, github_status = :ok, github_updated = :now REMOVE github_lease_until"),
		ConditionExpression: aws.String("github_ver = :v"),
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":ct": &types.AttributeValueMemberB{Value: ct}, ":ae": num(r.AccessExp.Unix()), ":re": num(r.RefreshExp.Unix()),
			":next": num(version + 1), ":v": num(version), ":ok": &types.AttributeValueMemberS{Value: "ok"},
			":now": num(time.Now().Unix()),
		},
	})
}

func (a *awsStore) MarkReauth(ctx context.Context, user string, version int64) error {
	_, err := a.conditional(ctx, &dynamodb.UpdateItemInput{
		Key:                 key(user),
		UpdateExpression:    aws.String("SET github_status = :s REMOVE github_lease_until"),
		ConditionExpression: aws.String("github_ver = :v"),
		ExpressionAttributeValues: map[string]types.AttributeValue{
			":s": &types.AttributeValueMemberS{Value: "reauth_required"}, ":v": num(version),
		},
	})
	return err
}

// APIKey returns user's API key of kind, decrypting only when its ciphertext changed.
func (a *awsStore) APIKey(ctx context.Context, user string, kind apiKeyKind) (string, error) {
	attr := kind.attr + "_ct"
	out, err := a.ddb.GetItem(ctx, &dynamodb.GetItemInput{
		TableName: &a.table, Key: key(user), ConsistentRead: aws.Bool(true), ProjectionExpression: aws.String(attr),
	})
	if err != nil {
		return "", err
	}
	ct, ok := out.Item[attr].(*types.AttributeValueMemberB)
	if !ok {
		return "", errNoAPIKey
	}
	cacheKey := kind.attr + "#" + user
	a.mu.Lock()
	c, hit := a.keys[cacheKey]
	a.mu.Unlock()
	if hit && bytes.Equal(c.ct, ct.Value) {
		return c.pair.Access, nil
	}
	k, err := a.seal.openAPIKey(ctx, user, kind, ct.Value)
	if err != nil {
		return "", err
	}
	a.mu.Lock()
	a.keys[cacheKey] = cachedPair{ct: bytes.Clone(ct.Value), pair: sealedPair{Access: k}}
	a.mu.Unlock()
	return k, nil
}

func (s *sealer) openAPIKey(ctx context.Context, user string, kind apiKeyKind, ct []byte) (string, error) {
	out, err := s.kms.Decrypt(ctx, &kms.DecryptInput{KeyId: &s.keyID, CiphertextBlob: ct,
		EncryptionContext: map[string]string{"purpose": kind.purpose, "user": user}})
	if err != nil {
		return "", err
	}
	if len(out.Plaintext) == 0 {
		return "", errors.New("sealed " + kind.attr + " api key is empty")
	}
	return string(out.Plaintext), nil
}

// LoadAppSecret reads META#github-app (written by workspace-gateway's /quark8s/admin/github), returning (nil, nil)
// when unconfigured. Plaintext is cached by ciphertext so KMS is only called when the secret changes.
func (a *awsStore) LoadAppSecret(ctx context.Context) (*appSecret, error) {
	out, err := a.ddb.GetItem(ctx, &dynamodb.GetItemInput{
		TableName:            &a.table,
		Key:                  map[string]types.AttributeValue{"pk": &types.AttributeValueMemberS{Value: appConfigPK}},
		ConsistentRead:       aws.Bool(true),
		ProjectionExpression: aws.String("client_id, client_secret_ct"),
	})
	if err != nil {
		return nil, err
	}
	cid, ok1 := out.Item["client_id"].(*types.AttributeValueMemberS)
	ct, ok2 := out.Item["client_secret_ct"].(*types.AttributeValueMemberB)
	if !ok1 || !ok2 || cid.Value == "" || len(ct.Value) == 0 {
		return nil, nil
	}
	a.mu.Lock()
	if len(a.appCT) > 0 && bytes.Equal(a.appCT, ct.Value) {
		pt := a.appPT
		a.mu.Unlock()
		return &appSecret{ClientID: cid.Value, ClientSecret: pt}, nil
	}
	a.mu.Unlock()

	dec, err := a.seal.kms.Decrypt(ctx, &kms.DecryptInput{
		KeyId:             &a.seal.keyID,
		CiphertextBlob:    ct.Value,
		EncryptionContext: map[string]string{"purpose": appConfigPurpose},
	})
	if err != nil {
		return nil, err
	}
	pt := string(dec.Plaintext)
	if pt == "" {
		return nil, errors.New("sealed github app client_secret is empty")
	}
	a.mu.Lock()
	a.appCT = bytes.Clone(ct.Value)
	a.appPT = pt
	a.mu.Unlock()
	return &appSecret{ClientID: cid.Value, ClientSecret: pt}, nil
}
