# CI (Jenkins)

One pipeline builds, scans and pushes the images of the services a push changed, then
writes the new tags into their Kubernetes manifests and commits them back to `main` in one
commit. `SERVICE` picks which service runs; `auto` works it out from the commit. The stages
are the same for all three.

## Layout

```
Jenkinsfile                    the pipeline, at the repo root
jenkins/vars/ecrLogin          find the ECR registry, docker login
jenkins/vars/buildImage        docker build
jenkins/vars/scanImage         trivy image, fails on the configured severities
jenkins/vars/pushImage         docker push
jenkins/vars/cleanupImage      docker image rm
jenkins/vars/updateManifests   rewrite the image line in k8s/<service>/deployment.yaml
jenkins/vars/pushManifests     commit and push those files in one commit
```

The Jenkinsfile loads the folder as a global library, `facegate-lib`, with
`@Library('facegate-lib') _`. Each file in `jenkins/vars` becomes a step named after the
file, so `ecrLogin(...)` in the pipeline is `jenkins/vars/ecrLogin.groovy`.

## Stages

`Detect Changes` decides what the run builds, and that is why the checkout is a stage here
rather than the job configuration: the decision needs the git history.

| Stage | What it does |
| --- | --- |
| `Detect Changes` | `checkout scm`, reads the last commit message, and works out the service list. An `auto` run ends as `NOT_BUILT` on a manifest commit from this pipeline (`[skip ci]`) or when the commit touched no service |
| `Prepare` | Checks that `docker`, `trivy`, `aws`, `git` and `curl` exist, that the Docker daemon is reachable, and that the GitHub credential exists. Then resolves the ECR registry, logs in, and works out one image reference per service |
| `Build Image` | `docker build` for each service, with its folder as context, tagged with the full ECR reference |
| `Scan Image` | `trivy image` on each new image, failing the build on `HIGH,CRITICAL` |
| `Push Image` | `docker push` of each reference |
| `Delete Image Locally` | `docker image rm` so the build box's disk does not fill with images |
| `Update Manifests` | Rewrites the one `image:` line in each changed service's `k8s/<service>/deployment.yaml` |
| `Push Manifests` | Commits every updated manifest in one commit and pushes it to the manifest branch |

`post { always }` runs the cleanup once more, so a failed build does not leave an image
behind either.

## Parameters

| Parameter | Default | Meaning |
| --- | --- | --- |
| `SERVICE` | `auto` | Which service to build: `auto`, `gateway`, `web` or `face-service`. `auto` builds only the services whose `app/<service>/` folder changed in the commit that triggered the build |
| `IMAGE_TAG` | empty | Version suffix. Empty uses the Jenkins build number. The full tag is `<service>-<version>` |
| `ECR_REPOSITORY` | `app` | ECR repository name, the same one Terraform creates |
| `AWS_REGION` | empty | Empty resolves it from the build environment, the AWS CLI config, then the instance metadata |
| `APP_DIR` | `app` | Build context is `<APP_DIR>/<service>` |
| `MANIFEST_DIR` | `k8s` | Updated file is `<MANIFEST_DIR>/<service>/deployment.yaml` |
| `MANIFEST_BRANCH` | `main` | Branch the manifest commit is pushed to |
| `GIT_CREDENTIALS_ID` | `git_hub` | Jenkins credential for GitHub |
| `TRIVY_SEVERITY` | `HIGH,CRITICAL` | Severities that fail the scan |
| `TRIVY_EXIT_CODE` | `1` | `0` turns the gate into a report only |
| `TRIVY_IGNORE_UNFIXED` | `true` | Ignore vulnerabilities with no fixed version yet |

## The credential

`git_hub`, of kind Username with password. The username is the GitHub account and the
password is a GitHub token with `repo` scope. It is used for the manifest push, and passed
to git as an `Authorization` header on that one command, so the token never lands in the
remote URL or in `.git/config`.

## How the registry is found

Nothing about the AWS account is written in the repository. `ecrLogin` takes the repository
name from `ECR_REPOSITORY`, resolves the region (parameter, environment, CLI config,
instance metadata, in that order), then asks ECR for the repository URI:

```bash
aws ecr describe-repositories --repository-names app --region us-east-1 \
  --query 'repositories[0].repositoryUri' --output text
```

The host part of that URI is the registry. Docker logs in with
`aws ecr get-login-password`, using the EC2 instance role, so there are no AWS keys in
Jenkins either. A different account or region needs no code change, only a parameter.

## One-time setup

1. **Shared library.** Manage Jenkins > System > Global Pipeline Libraries > Add:
   name `facegate-lib`, default version `main`, retrieval Modern SCM > Git > this
   repository, library path `jenkins`, Trusted on. Load implicitly stays off.
2. **Credential.** Manage Jenkins > Credentials > Add, ID `git_hub`, kind Username with
   password.
3. **Job.** New Item > Pipeline, Pipeline script from SCM > Git > this repository, branch
   `main`, script path `Jenkinsfile`.

The AWS side needs nothing: the instance role from `terraform/models/server` already has
ECR push rights.

## How to verify it worked

Push a real change to one service, for example one line in `app/gateway/nginx.conf`, and
leave `SERVICE` on `auto`. The run should build `gateway` only. Then:

```bash
# The image is in ECR, tagged gateway-<build number>.
aws ecr list-images --repository-name app --region us-east-1 \
  --query 'imageIds[?starts_with(imageTag, `gateway-`)].imageTag' --output table

# One manifest commit is on main.
git pull && git log --oneline -3

# The manifest points at the new image.
grep 'image:' k8s/gateway/deployment.yaml
```

The commit message looks like `ci(gateway): image gateway-7 [skip ci]`. The `[skip ci]` is
what `Detect Changes` looks for: the job's webhook trigger fires on the manifest push too,
and without the marker each build would start the next one.

To prove the scan gate works, run once with `TRIVY_SEVERITY=LOW`: the build fails on
findings the default severities ignore. Set `TRIVY_EXIT_CODE=0` to get the same report
without failing the build.

## Why it is built this way

- **One pipeline, one parameter.** Three services, one Jenkinsfile and one job; the service
  name is data, not a copy of the pipeline, and the commit decides it.
- **Scan before push.** A vulnerable image never reaches ECR, so nothing can deploy it.
- **The manifest edit is checked, not assumed.** `updateManifests` requires exactly one
  `image:` line in the file and exactly a one-line diff, and fails otherwise instead of
  quietly editing the wrong container.
- **The pipeline stops at the manifest commit.** Deployment belongs to Argo CD, which
  watches the manifests. CI does not hold cluster credentials.

## Notes

- Deploy is not here. `Push Manifests` updates `k8s/<service>/deployment.yaml`; Argo CD
  applies it.
- `docker`, `trivy` and `aws` come from `ansible/`. `Prepare` stops the build with a clear
  message if any of them is missing.
