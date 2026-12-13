# Jenkins CI

One pipeline for all three services. `SERVICE` picks which one; the stages are
the same.

```
Jenkinsfile                 the pipeline, at the repo root
jenkins/vars/buildImage     docker build
jenkins/vars/scanImage      trivy image, fails on the configured severities
jenkins/vars/pushImage      docker push
jenkins/vars/cleanupImage   docker image rm
jenkins/vars/updateManifests  image line in k8s/<service>/deployment.yaml
jenkins/vars/pushManifests  commit + push that file back
jenkins/vars/ecrLogin       resolve the ECR registry, docker login
```

## One-time setup in Jenkins

1. Manage Jenkins > System > Global Pipeline Libraries > Add:
   - Name: `facegate-lib`
   - Default version: `main`
   - Load implicitly: off
   - Allow default version to be overridden: off
   - Retrieval: Modern SCM > Git > this repository's URL
   - Library path: `jenkins`
   - Trusted: on

2. Credential: ID `git_hub`, kind Username with password, username `ossmaahmed`,
   password a GitHub token with `repo` scope. The job needs it for Push Manifests.

3. Job: New Item > Pipeline, Pipeline script from SCM > Git > this repository,
   branch `main`, script path `Jenkinsfile`.

The AWS side needs nothing: the Jenkins instance role already has ECR push
access (terraform/models/server), and the registry URI is read at run time.

## Notes

- Deploy is not here. Push Manifests updates the manifest; Argo CD applies it.
- The manifest commit carries `[skip ci]` so a push-triggered job does not loop.
- `docker`, `trivy` and `aws` are installed by ansible/roles; the pipeline stops
  in Prepare if any of them is missing.
