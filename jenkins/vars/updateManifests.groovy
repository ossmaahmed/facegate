// Points the Kubernetes Deployment of one service at the image that was just
// pushed. The service name decides the file: <manifestRoot>/<service>/deployment.yaml.
//
// Only the image line changes. The stage checks that the file has exactly one
// image line before touching it, and checks the resulting diff afterwards, so a
// wrong path or an unexpected file layout fails the build instead of quietly
// editing something else.
//
// Returns [path: <file>, changed: <true when the file really changed>].

def call(Map config = [:]) {
    String service = required(config, 'service')
    String image = required(config, 'image')
    String manifestRoot = (config.manifestRoot ?: 'k8s').toString().trim()
    String path = (config.manifestPath ?: "${manifestRoot}/${service}/deployment.yaml").toString().trim()

    if (sh(returnStatus: true, script: "test -f '${path}'") != 0) {
        error("updateManifests: '${path}' does not exist. The service name must match a folder under ${manifestRoot}/.")
    }

    int imageLines = sh(
        returnStdout: true,
        script: "grep -cE '^[[:space:]]*image:' '${path}' || true"
    ).trim() as Integer

    if (imageLines != 1) {
        error("updateManifests: expected exactly one image line in ${path}, found ${imageLines}. " +
              'Refusing to guess which container to change.')
    }

    sh """
        set -eu
        sed -i -E 's|^([[:space:]]*image:[[:space:]]*).*\$|\\1${image}|' '${path}'
    """

    List<String> diff = sh(
        returnStdout: true,
        script: "git diff --numstat -- '${path}' || true"
    ).trim().split('\n').findAll { it.trim() }

    if (diff.isEmpty()) {
        echo "${path} already points at ${image}; nothing to commit."
        return [path: path, changed: false]
    }

    String[] counts = diff[0].trim().split('\\s+')
    if (counts.length < 2 || counts[0] != '1' || counts[1] != '1') {
        error("updateManifests: the change to ${path} is not a single line replacement " +
              "(${diff[0].trim()}). Refusing to commit it.")
    }

    echo "${path}: image set to ${image}."
    return [path: path, changed: true]
}

private String required(Map config, String key) {
    String value = (config[key] ?: '').toString().trim()
    if (!value) {
        error("updateManifests: '${key}' is required.")
    }
    return value
}
