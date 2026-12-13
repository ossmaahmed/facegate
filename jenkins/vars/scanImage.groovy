// Scans one image with Trivy and fails the build when it finds a vulnerability
// at or above the configured severity.
//
// Severity and exit behaviour are arguments, not constants: the Jenkinsfile
// passes them from its parameters, so loosening or tightening the gate is a
// build parameter change, never a code change.

def call(Map config = [:]) {
    String image = required(config, 'image')
    String severity = (config.severity ?: 'HIGH,CRITICAL').toString().trim()
    String exitCode = (config.exitCode ?: 1).toString().trim()
    String cacheDir = (config.cacheDir ?: "${env.WORKSPACE}/.trivy-cache").toString().trim()
    // Trivy exports and extracts the whole image into TMPDIR before it scans, and
    // this instance has a small /tmp, so a multi-GB image such as face-service
    // fills it up. The work happens in a disk-backed directory instead, and it is
    // removed once the scan returns.
    String tmpDir = (config.tmpDir ?: "${env.JENKINS_HOME ?: '/var/lib/jenkins'}/trivy-tmp").toString().trim()
    boolean ignoreUnfixed = config.containsKey('ignoreUnfixed') ? (config.ignoreUnfixed as boolean) : true

    if (sh(returnStatus: true, script: 'command -v trivy >/dev/null 2>&1') != 0) {
        error('scanImage: trivy is not installed on this Jenkins agent.')
    }

    String flags = ignoreUnfixed ? '--ignore-unfixed' : ''
    echo "Scanning ${image} for ${severity} vulnerabilities (exit code ${exitCode})."

    int status = sh(
        returnStatus: true,
        script: """
            set -u
            mkdir -p '${tmpDir}' '${cacheDir}'
            TMPDIR='${tmpDir}' trivy image --no-progress \\
                --cache-dir '${cacheDir}' \\
                --severity '${severity}' \\
                --exit-code '${exitCode}' \\
                ${flags} \\
                '${image}'
            status=\$?
            rm -rf '${tmpDir}'
            exit \$status
        """
    )

    if (status != 0) {
        error("scanImage: Trivy reported ${severity} findings in ${image}. " +
              'Fix the image, or change the TRIVY_SEVERITY / TRIVY_EXIT_CODE parameters if this gate is too strict for this build.')
    }
}

private String required(Map config, String key) {
    String value = (config[key] ?: '').toString().trim()
    if (!value) {
        error("scanImage: '${key}' is required.")
    }
    return value
}
