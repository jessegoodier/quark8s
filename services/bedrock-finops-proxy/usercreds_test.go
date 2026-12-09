package main

import (
	"context"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/sts"
	"github.com/aws/aws-sdk-go-v2/service/sts/types"
)

type fakeSTS struct{ calls []*sts.AssumeRoleInput }

func (f *fakeSTS) AssumeRole(_ context.Context, in *sts.AssumeRoleInput, _ ...func(*sts.Options)) (*sts.AssumeRoleOutput, error) {
	f.calls = append(f.calls, in)
	exp := time.Now().Add(time.Hour)
	return &sts.AssumeRoleOutput{Credentials: &types.Credentials{
		AccessKeyId: aws.String("AKID" + *in.RoleSessionName), SecretAccessKey: aws.String("s"), SessionToken: aws.String("t"), Expiration: &exp,
	}}, nil
}

func TestUserCredsTagsAndCachesPerUser(t *testing.T) {
	f := &fakeSTS{}
	u := newUserCreds(f, "arn:aws:iam::123:role/invoker")
	ctx := context.Background()
	for _, user := range []string{"jane-doe", "jane-doe", "bob"} {
		c, err := u.For(user).Retrieve(ctx)
		if err != nil || c.AccessKeyID != "AKID"+user {
			t.Fatalf("%s: %v %q", user, err, c.AccessKeyID)
		}
	}
	if len(f.calls) != 2 { // jane-doe's second call hits the cache
		t.Fatalf("%d AssumeRole calls", len(f.calls))
	}
	in := f.calls[0]
	if *in.RoleArn != "arn:aws:iam::123:role/invoker" || *in.RoleSessionName != "jane-doe" || *in.DurationSeconds != 3600 ||
		len(in.Tags) != 1 || *in.Tags[0].Key != "user-id" || *in.Tags[0].Value != "jane-doe" {
		t.Fatalf("AssumeRole input %+v", in)
	}
}
