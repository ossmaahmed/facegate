// Pushes the already-tagged image to ECR. The reference is the one the build
// produced, so there is no second place where the tag is worked out.

def call(Map config = [:]) {
    String image = (config.image ?: '').toString().trim()
    if (!image) {
        error("pushImage: 'image' is required.")
    }

    if (sh(returnStatus: true, script: "docker image inspect '${image}' >/dev/null 2>&1") != 0) {
        error("pushImage: image '${image}' is not present on this agent. The build stage must run first.")
    }

    echo "Pushing ${image}."
    sh """
        set -eu
        docker push '${image}'
    """
}
