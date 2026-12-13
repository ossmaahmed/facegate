// Deletes the local image once it is in ECR, so the Jenkins disk does not fill
// up with builds. A missing image is not an error: this also runs in post, after
// a failed build.

def call(Map config = [:]) {
    String image = (config.image ?: '').toString().trim()
    if (!image) {
        error("cleanupImage: 'image' is required.")
    }

    if (sh(returnStatus: true, script: "docker image inspect '${image}' >/dev/null 2>&1") != 0) {
        echo "No local image ${image} to remove."
        return
    }

    echo "Removing the local copy of ${image}."
    sh """
        set -eu
        docker image rm --force '${image}'
    """
}
