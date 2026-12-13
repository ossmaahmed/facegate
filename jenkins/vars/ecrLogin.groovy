// Resolves the ECR registry at run time and logs Docker in to it.
//
// Nothing about the AWS account is written here: the repository name arrives as
// a parameter, the region is resolved from the build environment or the
// instance metadata, and the registry host plus repository URI are read back
// from ECR itself. The login uses the EC2 instance role, so no AWS keys exist
// anywhere in this repository or in Jenkins.
//
// Returns [uri: <registry>/<repository>, registry: <registry>, region: <region>].

def call(Map config = [:]) {
    String repositoryName = (config.repositoryName ?: '').trim()
    if (!repositoryName) {
        error('ecrLogin: repositoryName is required, for example the ECR_REPOSITORY parameter.')
    }

    requireTool('aws')
    requireTool('docker')
    requireTool('curl')

    String region = resolveRegion(config.region)

    echo "ECR: looking up repository '${repositoryName}' in region '${region}'."
    String repositoryUri = sh(
        returnStdout: true,
        script: "set -eu\n" +
                "aws ecr describe-repositories " +
                "--repository-names '${repositoryName}' " +
                "--region '${region}' " +
                "--query 'repositories[0].repositoryUri' --output text"
    ).trim()

    if (!repositoryUri || repositoryUri == 'None') {
        error("ecrLogin: ECR repository '${repositoryName}' was not found in region '${region}'. " +
              'Create it with the Terraform in terraform/, or pass the right ECR_REPOSITORY.')
    }

    String registry = repositoryUri.split('/')[0]
    echo "ECR: registry is ${registry}."

    sh """
        set -eu
        aws ecr get-login-password --region '${region}' \\
            | docker login --username AWS --password-stdin '${registry}'
    """

    return [uri: repositoryUri, registry: registry, region: region]
}

// Region order: the parameter, then the build environment, then the AWS CLI
// configuration, then the EC2 instance metadata. The last one keeps the
// pipeline working on a fresh Jenkins box that was never configured by hand.
private String resolveRegion(String override) {
    String region = (override ?: '').trim()
    if (region) {
        return region
    }

    region = (env.AWS_REGION ?: env.AWS_DEFAULT_REGION ?: '').trim()
    if (region) {
        return region
    }

    region = sh(returnStdout: true, script: 'aws configure get region 2>/dev/null || true').trim()
    if (region) {
        return region
    }

    region = sh(
        returnStdout: true,
        script: '''
            set -u
            token=$(curl -sS -X PUT "http://169.254.169.254/latest/api/token" \
                -H "X-aws-ec2-metadata-token-ttl-seconds: 60" 2>/dev/null || true)
            if [ -n "$token" ]; then
                curl -sS -H "X-aws-ec2-metadata-token: $token" \
                    http://169.254.169.254/latest/meta-data/placement/region 2>/dev/null || true
            else
                curl -sS http://169.254.169.254/latest/meta-data/placement/region 2>/dev/null || true
            fi
        '''
    ).trim()

    if (!region) {
        error('ecrLogin: could not resolve the AWS region. Set AWS_REGION on the job, ' +
              'configure a default region for the instance role, or run on EC2 where the ' +
              'instance metadata reports it.')
    }
    return region
}

// Fails the build here rather than three stages later with a confusing error.
private void requireTool(String tool) {
    int status = sh(returnStatus: true, script: "command -v ${tool} >/dev/null 2>&1")
    if (status != 0) {
        error("ecrLogin: '${tool}' is not installed on this Jenkins agent.")
    }
}
