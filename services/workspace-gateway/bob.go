package main

// Per-user Bob API key (POST /quark8s/bob). It is stored KMS-encrypted as bob_ct on USER#<id> and never enters
// the workspace: the image sets BOB_API_KEY=placeholder, and atenet-egress replaces Bob's `Authorization: apikey …`
// on api.us-east.bob.ibm.com with the real key from github-credential-provider (ate-secret://…/bob/api-key).
// Keep the attribute names and encryption context in sync with services/github-credential-provider/store.go.

import (
	"context"
	"log/slog"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
	"github.com/aws/aws-sdk-go-v2/service/kms"
)

const bobKeyPurpose = "bob-api-key"

// bobKey: printable ASCII without spaces, since egress puts it into an HTTP header.
var bobKey = regexp.MustCompile(`^[\x21-\x7e]{16,512}$`)

type bobKeyStore interface {
	SaveBobKey(ctx context.Context, user, key string) error
	DeleteBobKey(ctx context.Context, user string) error
}

type awsBobKeys struct {
	ddb          ddbAPI
	kms          kmsAPI
	table, keyID string
}

func (a *awsBobKeys) update(ctx context.Context, user, expr string, vals map[string]types.AttributeValue) error {
	vals[":now"] = &types.AttributeValueMemberN{Value: strconv.FormatInt(time.Now().Unix(), 10)}
	_, err := a.ddb.UpdateItem(ctx, &dynamodb.UpdateItemInput{TableName: &a.table,
		Key:                       map[string]types.AttributeValue{"pk": &types.AttributeValueMemberS{Value: "USER#" + user}},
		UpdateExpression:          aws.String(expr),
		ConditionExpression:       aws.String("attribute_exists(email)"),
		ExpressionAttributeValues: vals})
	return err
}

func (a *awsBobKeys) SaveBobKey(ctx context.Context, user, key string) error {
	out, err := a.kms.Encrypt(ctx, &kms.EncryptInput{KeyId: &a.keyID, Plaintext: []byte(key),
		EncryptionContext: map[string]string{"purpose": bobKeyPurpose, "user": user}})
	if err != nil {
		return err
	}
	return a.update(ctx, user, "SET bob_ct = :ct, bob_updated = :now",
		map[string]types.AttributeValue{":ct": &types.AttributeValueMemberB{Value: out.CiphertextBlob}})
}

func (a *awsBobKeys) DeleteBobKey(ctx context.Context, user string) error {
	return a.update(ctx, user, "SET bob_updated = :now REMOVE bob_ct", map[string]types.AttributeValue{})
}

func (g *gateway) saveBobKey(w http.ResponseWriter, r *http.Request, email string) {
	ctx := r.Context()
	ws, err := g.reg.Lookup(ctx, email)
	if err != nil || ws == nil {
		g.render(w, email, ws, errText(err, "You don't have a workspace yet."))
		return
	}
	e := requestLog{User: ws.User, Email: email, Action: "bob-key", Result: "saved", Ref: ws.Ref}
	notice, saved := "Saved. bob in your workspace uses this key from its next request.", time.Now()
	if r.PostFormValue("remove") == "1" {
		err = g.bob.DeleteBobKey(ctx, ws.User)
		e.Result, notice, saved = "removed", "Removed. bob in your workspace can no longer reach the Bob API.", time.Time{}
	} else {
		key := strings.TrimSpace(r.PostFormValue("key"))
		if !bobKey.MatchString(key) {
			g.render(w, email, ws, "That doesn't look like a Bob API key (16-512 characters, no spaces).")
			return
		}
		err = g.bob.SaveBobKey(ctx, ws.User, key)
	}
	if err != nil {
		slog.Error("bob key", "user", ws.User, "err", err)
		e.Result, e.Detail = "failed", err.Error()
		g.log(e)
		g.render(w, email, ws, "Saving failed. Try again.")
		return
	}
	g.log(e)
	ws.BobKeySaved = saved
	g.renderNotice(w, email, ws, "", notice)
}
