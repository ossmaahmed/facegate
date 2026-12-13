// Builds one service image from its own folder and tags it with the full ECR
// reference, so the push stage never has to retag anything.
//
// Everything about the build comes from the caller: the image reference, the
// build context and, optionally, the Dockerfile path (it defaults to the
// Dockerfile inside the context).

def call(Map config = [:]) {
    String image = required(config, 'image')
    String context = required(config, 'context')
    String dockerfile = (config.dockerfile ?: "${context}/Dockerfile").trim()

    if (sh(returnStatus: true, script: "test -d '${context}'") != 0) {
        error("buildImage: build context '${context}' does not exist in the workspace.")
    }
    if (sh(returnStatus: true, script: "test -f '${dockerfile}'") != 0) {
        error("buildImage: '${dockerfile}' does not exist in the workspace.")
    }

    echo "Building ${image} from ${context} (Dockerfile: ${dockerfile})."
    sh """
        set -eu
        docker build --tag '${image}' --file '${dockerfile}' '${context}'
    """

    return image
}

private String required(Map config, String key) {
    String value = (config[key] ?: '').toString().trim()
    if (!value) {
        error("buildImage: '${key}' is required.")
    }
    return value
}
