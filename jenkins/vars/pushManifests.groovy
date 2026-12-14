// Commits the changed manifests and pushes them back to the branch in one
// commit, which is what makes Argo CD notice the new images.
//
// The GitHub credential is the one the job already uses (git_hub by default).
// It is handed to git through an Authorization header on the single push
// command, so the token never appears in the remote URL, in .git/config or in
// the checkout that later stages use.

def call(Map config = [:]) {
    List<String> paths = (config.paths ?: []).collect { it.toString().trim() }.findAll { it }
    if (!paths) {
        error("pushManifests: 'paths' is required, the manifest files to commit.")
    }
    String credentialsId = (config.credentialsId ?: '').toString().trim()
    if (!credentialsId) {
        error("pushManifests: 'credentialsId' is required.")
    }
    String branch = (config.branch ?: 'main').toString().trim()
    String message = (config.message ?: "ci: update ${paths.join(', ')}").toString().trim()

    String remote = sh(returnStdout: true, script: 'git remote get-url origin').trim()
    if (!remote.startsWith('http')) {
        error("pushManifests: the origin remote is not an HTTP(S) URL (${remote}), so the GitHub credential cannot be used.")
    }

    withCredentials([usernamePassword(credentialsId: credentialsId,
                                      usernameVariable: 'GIT_USER',
                                      passwordVariable: 'GIT_PASS')]) {
        withEnv(["MANIFEST_PATHS=${paths.join(' ')}",
                 "MANIFEST_COMMIT_MESSAGE=${message}",
                 "MANIFEST_BRANCH=${branch}"]) {
            sh '''
                set -eu
                # The paths are repository paths without spaces, so the shell splits them here.
                git add -- $MANIFEST_PATHS

                if git diff --cached --quiet -- $MANIFEST_PATHS; then
                    echo "Nothing staged for $MANIFEST_PATHS; skipping the commit."
                    exit 0
                fi

                git -c user.name="$GIT_USER" \
                    -c user.email="$GIT_USER@users.noreply.github.com" \
                    commit -m "$MANIFEST_COMMIT_MESSAGE" -- $MANIFEST_PATHS

                auth=$(printf '%s:%s' "$GIT_USER" "$GIT_PASS" | base64 | tr -d '\n')

                if ! git -c credential.helper= -c "http.extraheader=AUTHORIZATION: basic $auth" \
                        push origin "HEAD:$MANIFEST_BRANCH"; then
                    echo "Push rejected; rebasing on origin/$MANIFEST_BRANCH and retrying once."
                    git -c credential.helper= -c "http.extraheader=AUTHORIZATION: basic $auth" \
                        pull --rebase origin "$MANIFEST_BRANCH"
                    git -c credential.helper= -c "http.extraheader=AUTHORIZATION: basic $auth" \
                        push origin "HEAD:$MANIFEST_BRANCH"
                fi

                git log --oneline -1
            '''
        }
    }
    echo "Manifests pushed to ${branch}: ${paths.join(', ')}."
}
