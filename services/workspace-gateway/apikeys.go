package main

// Per-user API keys for agents in the workspace (Bob: bob.go, Kiro: kiro.go, OpenRouter: openrouter.go,
// Anthropic: anthropic.go, OpenAI: openai.go). Each is stored KMS-encrypted on
// USER#<id> as <attr>_ct, with <attr>_updated, and never enters the workspace: github-credential-provider decrypts it
// for atenet-egress, which puts it into the agent's requests. The gateway only encrypts (IAM in github.tf).
// Keep the attribute names and encryption contexts in sync with services/github-credential-provider/store.go.

import (
	"context"
	"strconv"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
	"github.com/aws/aws-sdk-go-v2/service/kms"
)

// apiKeyKind names where one kind of key is stored and the KMS encryption-context purpose that seals it. The purpose
// keeps the kinds apart: a ciphertext copied from one attribute to another does not decrypt.
type apiKeyKind struct {
	attr    string // USER# attributes <attr>_ct and <attr>_updated
	purpose string // KMS encryption context {purpose, user}
}

var (
	bobAPIKey        = apiKeyKind{attr: "bob", purpose: "bob-api-key"}
	kiroAPIKey       = apiKeyKind{attr: "kiro", purpose: "kiro-api-key"}
	openrouterAPIKey = apiKeyKind{attr: "openrouter", purpose: "openrouter-api-key"}
	anthropicAPIKey  = apiKeyKind{attr: "anthropic", purpose: "anthropic-api-key"}
	openaiAPIKey     = apiKeyKind{attr: "openai", purpose: "openai-api-key"}
)

type apiKeyStore interface {
	SaveKey(ctx context.Context, user, key string) error
	DeleteKey(ctx context.Context, user string) error
}

type awsAPIKeys struct {
	kind         apiKeyKind
	ddb          ddbAPI
	kms          kmsAPI
	table, keyID string
}

func (a *awsAPIKeys) update(ctx context.Context, user, expr string, vals map[string]types.AttributeValue) error {
	vals[":now"] = &types.AttributeValueMemberN{Value: strconv.FormatInt(time.Now().Unix(), 10)}
	_, err := a.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{TableName: &a.table,
		Key:                       map[string]types.AttributeValue{"pk": &types.AttributeValueMemberS{Value: "USER#" + user}},
		UpdateExpression:          aws.String(expr),
		ConditionExpression:       aws.String("attribute_exists(email)"),
		ExpressionAttributeValues: vals})
	return err
}

func (a *awsAPIKeys) SaveKey(ctx context.Context, user, key string) error {
	out, err := a.kms.Encrypt(ctx, &kms.EncryptInput{KeyId: &a.keyID, Plaintext: []byte(key),
		EncryptionContext: map[string]string{"purpose": a.kind.purpose, "user": user}})
	if err != nil {
		return err
	}
	return a.update(ctx, user, "SET "+a.kind.attr+"_ct = :ct, "+a.kind.attr+"_updated = :now",
		map[string]types.AttributeValue{":ct": &types.AttributeValueMemberB{Value: out.CiphertextBlob}})
}

func (a *awsAPIKeys) DeleteKey(ctx context.Context, user string) error {
	return a.update(ctx, user, "SET "+a.kind.attr+"_updated = :now REMOVE "+a.kind.attr+"_ct", map[string]types.AttributeValue{})
}
