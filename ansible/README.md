# Jenkins box configuration (Ansible)

Terraform creates the Jenkins EC2 instance but leaves it empty. This playbook turns it into
a build server: Java 21, git, Jenkins with its plugins and an admin account, Docker, and
Trivy. Run it once after `terraform apply`, and again whenever a version is bumped.

## What it installs

| Role | What it does |
| --- | --- |
| `java` | OpenJDK 21 (`java-21-amazon-corretto`), which Jenkins needs to start |
| `git` | git, and `init.defaultBranch=main` system-wide |
| `jenkins` | Jenkins from the official stable RPM, its plugins, and the admin account |
| `docker` | Docker from the Amazon Linux 2023 repositories, enabled at boot, and the `jenkins` user added to the `docker` group |
| `trivy` | Trivy, pinned version, downloaded from its GitHub release and checked against the published sha256 |

The Jenkins role installs two plugins, `git` and `workflow-aggregator`, with the official
plugin installation manager. The manager jar and the Trivy archive are both pinned and
checksummed, so a rerun downloads nothing and changes nothing.

The admin account comes from `/var/lib/jenkins/init.groovy.d/basic-security.groovy`, a
template rendered from the password you pass at run time. The script runs on the first
start, creates the account, turns the setup wizard off, and is then deleted, so the password
is not left on disk and a restart never overwrites an existing account.

## How it finds the host

There is no host list. `inventory/aws_ec2.yml` uses the `amazon.aws.aws_ec2` plugin and asks
AWS for running instances tagged `AnsibleGroup=jenkins`, which is the tag
`terraform/models/server` puts on the instance. Host names come from the `Name` tag, and
Ansible connects to `public_ip_address` as `ec2-user`.

Two settings must match Terraform:

- `regions` in the inventory file: the value of `aws_region` in `terraform.tfvars`.
- `ansible_user: ec2-user`: the Amazon Linux 2023 login user.

`ansible.cfg` points at that inventory and at `roles/`, so every command below runs from the
`ansible/` directory.

## Prerequisites

- Terraform applied, and the instance running.
- `jenkins_key_name` set in `terraform.tfvars`, so port 22 is open to your address and
  Ansible can log in with the matching key.
- Ansible with the collections from `requirements.yml`, and `boto3` for the AWS inventory
  plugin.
- AWS credentials in the environment, for the inventory lookup only.

## Run it

```bash
cd ansible
ansible-galaxy collection install -r requirements.yml
ansible-inventory --graph
ansible-playbook playbooks/site.yml -e jenkins_admin_password='choose-a-password'
```

The password has no default on purpose: the playbook asserts on it and stops if it is empty.
Keep it somewhere safe, because the init script is deleted after the first start.

## How to verify it worked

Before the run, the inventory must find exactly one host:

```bash
ansible-inventory --graph
```

A second run must change nothing:

```bash
ansible-playbook playbooks/site.yml -e jenkins_admin_password='choose-a-password'
```

The summary should end with `changed=0`. Then check the box itself. Open a session through
Systems Manager, which needs no SSH:

```bash
aws ssm start-session --target "$(cd ../terraform && terraform output -raw jenkins_instance_id)"
```

Inside the session:

```bash
java -version
git --version
docker run --rm hello-world
trivy --version
sudo systemctl is-active jenkins
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/login
```

The last two should print `active` and `200`. Finally open `jenkins_url` from
`terraform output` in a browser and log in as `admin` with the password you passed.

## Why it is built this way

- **Roles with pinned versions and checksums.** A rerun installs nothing, and a build does
  not silently pick up a new Trivy or plugin manager.
- **The admin account comes from `init.groovy.d`, not from the setup wizard.** The box is
  usable the moment the playbook finishes, with no browser step, and the password is not
  stored in `config.xml`.
- **Docker group last, then a handler.** A running process keeps the groups it started with,
  so Jenkins only sees the `docker` group after a restart. The handler fires only when the
  group was actually added.
- **Dynamic inventory.** The instance is found by its Terraform tag, so a rebuilt box with a
  new IP needs no file edit.
