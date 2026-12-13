// Commits the changed manifest and pushes it back to the branch, which is what
// makes Argo CD notice the new image.
//
// The GitHub credential is the one the job already uses (git_hub by default).
// It is handed to git through an Authorization header on the single push
// command, so the token never appears in the remote URL, in .git/config or in
// the checkout that later stages use.

def call(Map config = [:]) {
    String path = (config.path ?: '').toString().trim()
    if (!path) {
        error("pushManifests: 'path' is required.")
    }
    String credentialsId = (config.credentialsId ?: '').toString().trim()
    if (!credentialsId) {
        error("pushManifests: 'credentialsId' is required.")
    }
    String branch = (config.branch ?: 'main').toString().trim()
    String message = (config.message ?: "ci: update ${path}").toString().trim()
    boolean changed = config.containsKey('changed') ? (config.changed as boolean) : true

    if (!changed) {
        echo "No manifest change to push."
        return
    }

    String remote = sh(returnStdout: true, script: 'git remote get-url origin').trim()
    if (!remote.startsWith('http')) {
        error("pushManifests: the origin remote is not an HTTP(S) URL (${remote}), so the GitHub credential cannot be used.")
    }

    withCredentials([usernamePassword(credentialsId: credentialsId,
                                      usernameVariable: 'GIT_USER',
                                      passwordVariable: 'GIT_PASS')]) {
        withEnv(["MANIFEST_PATH=${path}",
                 "MANIFEST_COMMIT_MESSAGE=${message}",
                 "MANIFEST_BRANCH=${branch}"]) {
            sh '''
                set -eu
                git add -- "$MANIFEST_PATH"

                if git diff --cached --quiet -- "$MANIFEST_PATH"; then
                    echo "Nothing staged for $MANIFEST_PATH; skipping the commit."
                    exit 0
                fi

                git -c user.name="$GIT_USER" \
                    -c user.email="$GIT_USER@users.noreply.github.com" \
                    commit -m "$MANIFEST_COMMIT_MESSAGE" -- "$MANIFEST_PATH"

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
    echo "Manifest pushed to ${branch}."
}
