// FaceGate CI. One pipeline for all three services: it works out which service
// the pushed commit changed and runs the same stages for each of them.
//
//   Detect Changes -> Prepare -> Build Image -> Scan Image -> Push Image
//                  -> Delete Image Locally -> Update Manifests -> Push Manifests
//
// The stage logic lives in the shared library under jenkins/vars, loaded as the
// global library `facegate-lib` (see the README in jenkins/). Nothing here knows
// the AWS account, region or registry: the ECR repository name is a parameter
// and the registry URI is read back from ECR at run time.
//
// The pipeline stops at Push Manifests. Deployment is Argo CD's job.

@Library('facegate-lib') _

// Services to build in this run, filled by Detect Changes and used by every stage after it.
def services = []
// service -> full image reference, filled by Prepare and replaced by Build Image.
def images = [:]
// Manifest files that really changed, filled by Update Manifests and committed once at the end.
def manifestPaths = []

pipeline {
    agent any

    parameters {
        choice(name: 'SERVICE', choices: ['auto', 'gateway', 'web', 'face-service'],
               description: 'Service to build. auto builds only the services whose app/<service>/ folder changed in the commit that triggered the build.')
        string(name: 'IMAGE_TAG', defaultValue: '',
               description: 'Version suffix for the image tag. Empty uses the Jenkins build number. The full tag is <service>-<version>.')
        string(name: 'ECR_REPOSITORY', defaultValue: 'app',
               description: 'ECR repository name (terraform variable ecr_repository_name). All services push to this one repository.')
        string(name: 'AWS_REGION', defaultValue: '',
               description: 'AWS region. Empty resolves it from the build environment, the AWS CLI config, or the EC2 instance metadata.')
        string(name: 'APP_DIR', defaultValue: 'app',
               description: 'Directory holding the services; the build context is <APP_DIR>/<service>.')
        string(name: 'MANIFEST_DIR', defaultValue: 'k8s',
               description: 'Directory holding the manifests; the updated file is <MANIFEST_DIR>/<service>/deployment.yaml.')
        string(name: 'MANIFEST_BRANCH', defaultValue: 'main',
               description: 'Branch the updated manifest is pushed to.')
        string(name: 'GIT_CREDENTIALS_ID', defaultValue: 'git_hub',
               description: 'Jenkins credential ID for GitHub. Username with password; the username is the GitHub account.')
        string(name: 'TRIVY_SEVERITY', defaultValue: 'HIGH,CRITICAL',
               description: 'Severities that fail the scan.')
        string(name: 'TRIVY_EXIT_CODE', defaultValue: '1',
               description: 'Trivy exit code when findings match. 0 turns the gate into a report only.')
        booleanParam(name: 'TRIVY_IGNORE_UNFIXED', defaultValue: true,
               description: 'Ignore vulnerabilities that have no fixed version yet.')
    }

    options {
        timestamps()
        disableConcurrentBuilds()
        buildDiscarder(logRotator(numToKeepStr: '20'))
    }

    stages {
        stage('Detect Changes') {
            steps {
                script {
                    // The checkout lives here, not in the job config, because the
                    // decision below needs the git history of this commit.
                    checkout scm

                    String message = sh(returnStdout: true, script: 'git log -1 --pretty=%B').trim()
                    // A webhook run always uses auto, and the only commits carrying this
                    // marker are the manifest commits this pipeline pushes, so rebuilding
                    // them would loop forever. A manual run that names a service is an
                    // explicit request and goes ahead.
                    if (params.SERVICE == 'auto' && message.contains('[skip ci]')) {
                        stopWithoutBuilding("the last commit is a manifest commit from this pipeline ('[skip ci]')")
                    } else {
                        services = params.SERVICE == 'auto' ? changedServices() : [params.SERVICE.trim()]
                        if (!services) {
                            stopWithoutBuilding('no service folder under the app directory changed in the last commit')
                        } else {
                            echo "Services to build: ${services.join(', ')}"
                        }
                    }
                }
            }
        }

        stage('Prepare') {
            when {
                expression { env.SKIP_BUILD != 'true' }
            }
            steps {
                script {
                    for (String tool : ['docker', 'trivy', 'aws', 'git', 'curl']) {
                        if (sh(returnStatus: true, script: "command -v ${tool} >/dev/null 2>&1") != 0) {
                            error("Prepare: '${tool}' is not installed on this Jenkins agent. See ansible/roles for the packages this box needs.")
                        }
                    }
                    if (sh(returnStatus: true, script: 'docker info >/dev/null 2>&1') != 0) {
                        error('Prepare: the Docker daemon is not reachable for this user. Check that the jenkins user is in the docker group.')
                    }
                    try {
                        withCredentials([usernamePassword(credentialsId: params.GIT_CREDENTIALS_ID,
                                                          usernameVariable: 'GIT_PREFLIGHT_USER',
                                                          passwordVariable: 'GIT_PREFLIGHT_PASS')]) {
                            sh 'true'
                        }
                    } catch (Exception ignored) {
                        error("Prepare: the Jenkins credential '${params.GIT_CREDENTIALS_ID}' is missing or is not a Username with password credential.")
                    }

                    def ecr = ecrLogin(repositoryName: params.ECR_REPOSITORY, region: params.AWS_REGION)
                    String version = (params.IMAGE_TAG ?: '').trim() ?: env.BUILD_NUMBER
                    for (String service : services) {
                        images[service] = "${ecr.uri}:${service}-${version}"
                    }
                    echo "Images for this build: ${images.values().join(', ')}"
                }
            }
        }

        stage('Build Image') {
            when {
                expression { env.SKIP_BUILD != 'true' }
            }
            steps {
                script {
                    for (String service : services) {
                        images[service] = buildImage(image: images[service], context: "${params.APP_DIR}/${service}")
                    }
                }
            }
        }

        stage('Scan Image') {
            when {
                expression { env.SKIP_BUILD != 'true' }
            }
            steps {
                script {
                    for (String service : services) {
                        scanImage(image: images[service],
                                  severity: params.TRIVY_SEVERITY,
                                  exitCode: params.TRIVY_EXIT_CODE,
                                  ignoreUnfixed: params.TRIVY_IGNORE_UNFIXED)
                    }
                }
            }
        }

        stage('Push Image') {
            when {
                expression { env.SKIP_BUILD != 'true' }
            }
            steps {
                script {
                    for (String service : services) {
                        pushImage(image: images[service])
                    }
                }
            }
        }

        stage('Delete Image Locally') {
            when {
                expression { env.SKIP_BUILD != 'true' }
            }
            steps {
                script {
                    for (String service : services) {
                        cleanupImage(image: images[service])
                    }
                }
            }
        }

        stage('Update Manifests') {
            when {
                expression { env.SKIP_BUILD != 'true' }
            }
            steps {
                script {
                    manifestPaths = []
                    for (String service : services) {
                        Map manifest = updateManifests(service: service,
                                                       image: images[service],
                                                       manifestRoot: params.MANIFEST_DIR)
                        if (manifest.changed) {
                            manifestPaths << manifest.path
                        }
                    }
                    echo(manifestPaths ? "Manifests to commit: ${manifestPaths.join(', ')}" : 'No manifest changed.')
                }
            }
        }

        stage('Push Manifests') {
            when {
                expression { env.SKIP_BUILD != 'true' }
            }
            steps {
                script {
                    // One commit for every updated manifest: one push event, one build.
                    if (manifestPaths) {
                        pushManifests(paths: manifestPaths,
                                      branch: params.MANIFEST_BRANCH,
                                      credentialsId: params.GIT_CREDENTIALS_ID,
                                      message: "ci(${services.join(',')}): image ${imageTags(services, images)} [skip ci]")
                    } else {
                        echo 'Nothing to push: the manifests already point at this build.'
                    }
                }
            }
        }
    }

    post {
        success {
            echo "Done. ${services.join(', ')} is ${imageTags(services, images)} and ${manifestPaths ? manifestPaths.join(', ') : 'no manifest'} is on ${params.MANIFEST_BRANCH}."
        }
        always {
            script {
                if (env.SKIP_BUILD == 'true') {
                    currentBuild.result = 'NOT_BUILT'
                }
                // The stage above already removed them; this covers failed builds.
                for (String service : services) {
                    if (images[service]) {
                        cleanupImage(image: images[service])
                    }
                }
            }
        }
    }
}

// The commit that triggered the build decides what to build: a change anywhere
// under app/<service>/ belongs to that service.
def changedServices() {
    String appDir = (params.APP_DIR ?: 'app').toString().trim()
    // A shallow checkout has no previous commit to compare with, so say that instead
    // of failing on a git error nobody can read.
    if (sh(returnStatus: true, script: 'git rev-parse --verify --quiet HEAD~1 >/dev/null') != 0) {
        error('Detect Changes: the previous commit is not in this checkout, so the change set cannot be read. Turn off "Shallow clone" on the Git source of this job.')
    }
    def paths = changedPaths(sh(returnStdout: true, script: 'git diff --name-only HEAD~1 HEAD'))

    def found = new LinkedHashSet()
    for (String path : paths) {
        String service = serviceFromPath(path, appDir)
        // A service is a folder under app/ with a Dockerfile; anything else there is not buildable.
        if (service != null && fileExists("${appDir}/${service}/Dockerfile")) {
            found << service
        }
    }
    return found.sort()
}

// The CPS transformer cannot compile a spread expression, so the git output is
// parsed here, outside CPS.
@NonCPS
def changedPaths(String output) {
    return output.trim().split('\n')*.trim().findAll { it }
}

// The service folder a changed path belongs to, or null when the path is not
// under app/<service>/. The regex runs here, outside CPS, because a Matcher is
// not serializable: as a local in the calling method it would be held across the
// fileExists step and fail the build.
@NonCPS
def serviceFromPath(String path, String appDir) {
    def match = path =~ ('^' + java.util.regex.Pattern.quote(appDir) + '/([^/]+)/')
    return match.find() ? match.group(1) : null
}

// The image tags without the registry, in the same order as the services.
def imageTags(def serviceList, def imageMap) {
    return serviceList.collect { imageMap[it].tokenize(':').last() }.join(' ')
}

// Skips the build without failing it: nothing to build is not an error, and a red
// build for it would teach everyone to ignore red builds. Every stage after Detect
// Changes checks this flag, and the post block turns it into a NOT_BUILT result.
def stopWithoutBuilding(String reason) {
    env.SKIP_BUILD = 'true'
    echo "Stopped before building: ${reason}."
}
