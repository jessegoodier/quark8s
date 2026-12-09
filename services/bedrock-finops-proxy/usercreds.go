package main

import (
	"sync"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials/stscreds"
	"github.com/aws/aws-sdk-go-v2/service/sts/types"
)

// userCreds hands out credentials for the invoker role, assumed once per user with session tag user-id=<id> and
// session name <id>. CUR 2.0 then attributes each Bedrock call to the user (line_item_iam_principal and the
// iamPrincipal/user-id cost allocation tag). The id, never the email, goes to AWS billing.
type userCreds struct {
	sts  stscreds.AssumeRoleAPIClient
	role string
	mu   sync.Mutex
	// One cache per user seen; add LRU eviction if scaling past thousands of active users.
	byUser map[string]*aws.CredentialsCache
}

func newUserCreds(client stscreds.AssumeRoleAPIClient, role string) *userCreds {
	return &userCreds{sts: client, role: role, byUser: map[string]*aws.CredentialsCache{}}
}

func (u *userCreds) For(user string) aws.CredentialsProvider {
	u.mu.Lock()
	defer u.mu.Unlock()
	c, ok := u.byUser[user]
	if !ok {
		c = aws.NewCredentialsCache(stscreds.NewAssumeRoleProvider(u.sts, u.role, func(o *stscreds.AssumeRoleOptions) {
			o.RoleSessionName = user // ids are DNS labels (registry.go userIDs), valid session-name characters
			o.Tags = []types.Tag{{Key: aws.String("user-id"), Value: aws.String(user)}}
			o.Duration = time.Hour // the maximum for a role chained from Pod Identity
		}))
		u.byUser[user] = c
	}
	return c
}
