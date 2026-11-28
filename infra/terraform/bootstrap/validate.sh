#!/usr/bin/env bash
# Validates every bootstrap/iam/*.json with IAM Access Analyzer, rendered the
# way main.tf renders it (each <PLACEHOLDER> replaced by its variable).
#
#   bash bootstrap/validate.sh bootstrap/bootstrap.tfvars   # the person applying bootstrap
#   bash bootstrap/validate.sh                              # CI: values from the environment
#
# Without a tfvars file it reads ACCOUNT_ID, PROJECT_NAME, SES_FROM_DOMAIN,
# SITE_DOMAIN, ZONE_NAME and ZONE_ID. Its only AWS call is
# `aws accessanalyzer validate-policy`, which sends the policy text and reads
# nothing in the account: any credentials allowed that one action will do.
#
# Fails closed: on a missing value, a placeholder left after rendering, a
# failed call or unreadable answer, any ERROR or SECURITY_WARNING, and any
# other finding not in access-analyzer-allowlist.json (each entry says why
# that finding is accepted).
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
allowlist="$here/access-analyzer-allowlist.json"
tfvars=${1:-}
if [[ -n "$tfvars" && ! -f "$tfvars" ]]; then
  echo "::error::No such file: $tfvars" >&2
  exit 1
fi

# placeholder : tfvars variable : environment variable
values=()
for spec in ACCOUNT_ID:account_id:ACCOUNT_ID PREFIX:project_name:PROJECT_NAME \
  SES_FROM_DOMAIN:ses_from_domain:SES_FROM_DOMAIN SITE_DOMAIN:site_domain:SITE_DOMAIN \
  ZONE_NAME:zone_name:ZONE_NAME ZONE_ID:zone_id:ZONE_ID; do
  IFS=: read -r placeholder var env <<<"$spec"
  if [[ -n "$tfvars" ]]; then
    v=$(sed -n -E "s/^[[:space:]]*$var[[:space:]]*=[[:space:]]*\"([^\"]*)\".*/\1/p" "$tfvars" | tail -n 1)
  else
    v=${!env:-}
  fi
  if [[ -z "$v" ]]; then
    echo "::error::${tfvars:+$tfvars: }${tfvars:+$var}${tfvars:-$env} is not set" >&2
    exit 1
  fi
  values+=("$placeholder=$v")
done

jq -e 'type == "array" and all(.[];
         (.file, .issueCode, .details | type == "string")
         and (.findingType == "WARNING" or .findingType == "SUGGESTION")
         and (.reason | type == "string" and length > 0))' "$allowlist" >/dev/null || {
  echo "::error::$allowlist: each entry needs file, findingType (WARNING or SUGGESTION), issueCode, details and a reason" >&2
  exit 1
}

failed=0
seen=" "
for path in "$here"/iam/*.json; do
  stem=$(basename "$path" .json)
  doc=$(<"$path")
  for kv in "${values[@]}"; do
    doc=${doc//"<${kv%%=*}>"/"${kv#*=}"}
  done
  if [[ "$doc" =~ \<[A-Z_]+\> ]]; then
    echo "::error::iam/$stem.json: placeholder ${BASH_REMATCH[0]} left after rendering" >&2
    failed=1
    continue
  fi

  if [[ "$stem" == *-trust ]]; then
    kind=(--policy-type RESOURCE_POLICY --validate-policy-resource-type AWS::IAM::AssumeRolePolicyDocument)
  else
    kind=(--policy-type IDENTITY_POLICY)
  fi
  if ! out=$(aws accessanalyzer validate-policy "${kind[@]}" --policy-document "$doc" --output json) ||
    ! jq -e '.findings | type == "array"' <<<"$out" >/dev/null; then
    echo "::error::iam/$stem.json: the validate-policy call failed (not counted as 0 findings)" >&2
    failed=1
    continue
  fi

  count=0
  while IFS= read -r f; do
    count=$((count + 1))
    type=$(jq -r .findingType <<<"$f")
    code=$(jq -r .issueCode <<<"$f")
    at=$(jq -r .at <<<"$f")
    reason=$(jq -r --argjson f "$f" --arg file "$stem" \
      'map(select(.file == $file and .findingType == $f.findingType and .issueCode == $f.issueCode
                  and .details == $f.findingDetails)) | .[0].reason // empty' "$allowlist")
    if [[ -n "$reason" ]]; then
      echo "iam/$stem.json: allowlisted $type $code at $at: $reason"
      seen="$seen$stem/$type/$code "
    else
      echo "::error::iam/$stem.json: $type $code at $at: $(jq -r .findingDetails <<<"$f")" >&2
      failed=1
    fi
  done < <(jq -c '.findings[] | . + {at: ([.locations[]? | .path // [] | map(.value // .key // .index | tostring) | join(".")] | join(", "))}' <<<"$out")
  # A jq error inside < <(...) is not seen by set -e: count instead.
  if [[ "$count" != "$(jq '.findings | length' <<<"$out")" ]]; then
    echo "::error::iam/$stem.json: read $count of $(jq '.findings | length' <<<"$out") findings" >&2
    failed=1
  fi
  echo "iam/$stem.json: $count finding(s)"
done

# An entry nothing produces any more is stale: remove it.
while IFS= read -r key; do
  [[ "$seen" == *" $key "* ]] || echo "::warning::access-analyzer-allowlist.json: $key did not occur; remove the entry"
done < <(jq -r '.[] | "\(.file)/\(.findingType)/\(.issueCode)"' "$allowlist")

if [[ "$failed" != 0 ]]; then
  echo "::error::IAM Access Analyzer: fix the findings above, or allowlist a WARNING or SUGGESTION with its reason" >&2
  exit 1
fi
echo "IAM Access Analyzer: every finding is allowlisted"
