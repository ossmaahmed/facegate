// FaceGate CI. One pipeline for all three services: pick the service with the
// SERVICE parameter and the same stages run for it.
//
//   Build Image -> Scan Image -> Push Image -> Delete Image Locally
//               -> Update Manifests -> Push Manifests
//
// The stage logic lives in the shared library under jenkins/vars, loaded as the
// global library `facegate-lib` (see the README in jenkins/). Nothing here knows
// the AWS account, region or registry: the ECR repository name is a parameter
// and the registry URI is read back from ECR at run time.
//
// The pipeline stops at Push Manifests. Deployment is Argo CD's job.

@Library('facegate-lib') _

def imageRef = null
def manifest = null

pipeline {
    agent any

    parameters {
        choice(name: 'SERVICE', choices: ['gateway', 'web', 'face-service'],
               description: 'Service to build. Must match a folder under the app directory and a folder under the manifest directory.')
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
        stage('Prepare') {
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

                    Map ecr = ecrLogin(repositoryName: params.ECR_REPOSITORY, region: params.AWS_REGION)
                    String version = (params.IMAGE_TAG ?: '').trim() ?: env.BUILD_NUMBER
                    imageRef = "${ecr.uri}:${params.SERVICE}-${version}"
                    echo "Image for this build: ${imageRef}"
                }
            }
        }

        stage('Build Image') {
            steps {
                script {
                    imageRef = buildImage(image: imageRef, context: "${params.APP_DIR}/${params.SERVICE}")
                }
            }
        }

        stage('Scan Image') {
            steps {
                script {
                    scanImage(image: imageRef,
                              severity: params.TRIVY_SEVERITY,
                              exitCode: params.TRIVY_EXIT_CODE,
                              ignoreUnfixed: params.TRIVY_IGNORE_UNFIXED)
                }
            }
        }

        stage('Push Image') {
            steps {
                script {
                    pushImage(image: imageRef)
                }
            }
        }

        stage('Delete Image Locally') {
            steps {
                script {
                    cleanupImage(image: imageRef)
                }
            }
        }

        stage('Update Manifests') {
            steps {
                script {
                    manifest = updateManifests(service: params.SERVICE,
                                               image: imageRef,
                                               manifestRoot: params.MANIFEST_DIR)
                }
            }
        }

        stage('Push Manifests') {
            steps {
                script {
                    pushManifests(path: manifest.path,
                                  changed: manifest.changed,
                                  branch: params.MANIFEST_BRANCH,
                                  credentialsId: params.GIT_CREDENTIALS_ID,
                                  message: "ci(${params.SERVICE}): image ${imageRef.tokenize(':').last()} [skip ci]")
                }
            }
        }
    }

    post {
        success {
            echo "Done. ${params.SERVICE} is ${imageRef} and ${manifest?.path ?: 'the manifest'} is on ${params.MANIFEST_BRANCH}."
        }
        always {
            script {
                // The stage above already removed it; this covers failed builds.
                if (imageRef) {
                    cleanupImage(image: imageRef)
                }
            }
        }
    }
}
