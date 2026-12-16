# AWS infrastructure (Terraform)

This configuration creates the AWS side the rest of the project runs on: the network, the
Jenkins build box, the EKS cluster, one ECR repository for all three images, and the IAM
roles the cluster add-ons need. Run it once, then configure the box with `ansible/`.

## What it creates

| Module | Resources |
| --- | --- |
| `models/vpc` | VPC, two public and two private subnets across two Availability Zones, internet gateway, one NAT gateway, route tables, a network ACL per subnet group, and an EC2 API interface endpoint in the first private subnet |
| `models/server` | Jenkins EC2 instance (Amazon Linux 2023, `t3.small`, 30 GB gp3) in the first public subnet, its security group, an instance profile with SSM and ECR push rights, tagged `AnsibleGroup=jenkins` for the Ansible inventory |
| `models/eks` | EKS cluster with a public and a private API endpoint, a managed node group of three `t3.small` workers (minimum 2, maximum 3) in the private subnets, the add-ons `vpc-cni` (network policy enforcement on), `kube-proxy`, `coredns` and `aws-ebs-csi-driver`, plus two IRSA roles: one for the EBS CSI driver and one for the AWS Load Balancer Controller |
| `models/ecr` | One private repository (`app` by default), immutable tags, scan on push, keep the most recent 30 images |

`vpc-cni` runs with prefix delegation on. With its defaults a `t3.small` node stops at 11
pods: the CNI gives every pod its own secondary IP address and the instance type only
allows 12 addresses across its network interfaces, one of them the node's own. The cluster
hit that limit and new pods stayed `Pending`. Prefix delegation makes the CNI attach `/28`
prefixes instead, 16 addresses at a time, which lifts the ceiling to 110 pods per node with
no extra node and no extra cost. The trade is address use: each node holds at least one
`/28` block from its subnet, so the private subnets need 16 addresses of headroom per node
rather than one per pod. Nodes already running keep their old limit until the node group
replaces them.

The Jenkins instance has no `user_data`. It is an empty Amazon Linux 2023 box with the
`AnsibleGroup=jenkins` tag, and `ansible/` is what installs everything on it.

State is in S3: the bucket and key are in `backend.tf`, encryption is on, and locking uses
`use_lockfile`.

**The AWS Load Balancer Controller is not installed by this configuration.** Terraform
creates only its IAM role. Until the controller is installed with Helm, the Ingress in
`k8s/` is not served and no ALB is created. The install command is further down this file.

## Requirements

- Terraform 1.11 or later. `backend.tf` uses `use_lockfile`, which is stable from 1.11.
- AWS credentials that can create VPC, EC2, IAM, EKS and ECR resources.
- An S3 bucket for state. It is not created here: put its name and key in `backend.tf`, turn
  on versioning, and allow the caller read, write and delete on the state object and on its
  `.tflock` lock file.
- An EC2 key pair in the region. `ansible/` connects over SSH, and port 22 is only opened
  when `jenkins_key_name` is set, so set it.
- Your own public address as a `/32`. It is the only door to Jenkins and to the Kubernetes
  API.

If `terraform init` returns `403 Forbidden`, the identity cannot reach the bucket. Fix the
IAM permissions instead of switching to local state.

## Apply order

Terraform orders the modules itself, so there is nothing to target by hand: the network
comes first, then Jenkins, EKS and ECR, and inside EKS the node group comes before the
add-ons that need nodes.

1. Create the variables file and fill it in:

   ```bash
   cd terraform
   cp terraform.tfvars.example terraform.tfvars
   ```

   Required: `aws_region`, `availability_zones`, `public_subnet_cidrs`,
   `private_subnet_cidrs`, `jenkins_admin_cidr`, `eks_public_access_cidrs`. Set
   `jenkins_key_name` to your key pair, because Ansible needs SSH.

2. Initialise, check, and apply:

   ```bash
   terraform init
   terraform fmt -recursive
   terraform validate
   terraform plan
   terraform apply
   ```

   The apply takes about 15 to 20 minutes, most of it the EKS cluster and node group.

3. Point kubectl at the cluster:

   ```bash
   aws eks update-kubeconfig --region us-east-1 --name "$(terraform output -raw eks_cluster_name)"
   ```

   Use the region you set in `aws_region`.

Two variables control access, and both must stay narrow:

- `jenkins_admin_cidr`: the only address allowed to reach Jenkins on 8080 and 22. Use your
  own address as a `/32`.
- `eks_public_access_cidrs`: the addresses allowed to reach the public Kubernetes API
  endpoint. It is separate from `jenkins_admin_cidr` on purpose, so opening one door does not
  open the other.

Never set either one to `0.0.0.0/0`.

`terraform.tfvars` is gitignored, so real addresses stay out of the repository. The example
file lists every variable you have to set, with a comment on each, plus a few optional
overrides.

## Outputs

| Output | What it is |
| --- | --- |
| `jenkins_url` | `http://<public dns>:8080`, the Jenkins address once Ansible has installed it |
| `jenkins_instance_id` | Instance ID, used as the target for SSM sessions |
| `eks_cluster_name` | Cluster name, used by `update-kubeconfig` and by Helm |
| `eks_cluster_endpoint` | Kubernetes API endpoint |
| `ecr_repository_url` | The repository all three images are pushed to |
| `private_subnet_ids` | Subnets the worker nodes run in |
| `alb_controller_role_arn` | Role the load balancer controller's service account assumes |

## How to verify it worked

```bash
terraform output
```

Then check each piece:

```bash
# The instance exists and is running.
aws ec2 describe-instances \
  --filters 'Name=tag:AnsibleGroup,Values=jenkins' 'Name=instance-state-name,Values=running' \
  --query 'Reservations[].Instances[].[InstanceId,PublicDnsName]' --output table

# The nodes joined the cluster. Expect three, all Ready.
kubectl get nodes

# The four add-ons are active.
aws eks list-addons --cluster-name "$(terraform output -raw eks_cluster_name)" --region us-east-1

# The repository exists.
aws ecr describe-repositories --repository-names app --region us-east-1
```

Jenkins does not answer on `jenkins_url` yet. That is the next stage, `ansible/`.

## Install the load balancer controller

Run this once per cluster, after the cluster is up. It is the only step here that is not
Terraform.

```bash
helm repo add eks https://aws.github.io/eks-charts
helm repo update
helm install aws-load-balancer-controller eks/aws-load-balancer-controller \
  --namespace kube-system \
  --set clusterName="$(terraform output -raw eks_cluster_name)" \
  --set region=us-east-1 \
  --set serviceAccount.create=true \
  --set serviceAccount.name=aws-load-balancer-controller \
  --set serviceAccount.annotations."eks\.amazonaws\.com/role-arn"="$(terraform output -raw alb_controller_role_arn)"
```

Check it:

```bash
kubectl -n kube-system rollout status deployment/aws-load-balancer-controller
```

The service account name is fixed: the role's trust policy allows
`system:serviceaccount:kube-system:aws-load-balancer-controller` and nothing else.

## Why it is built this way

- **Jenkins on EC2, not in the cluster.** It builds images with Docker and needs a real disk
  for them, and keeping it outside means a cluster rebuild never takes CI with it.
- **No AWS keys anywhere.** The instance profile carries ECR push rights, so the pipeline
  authenticates with the instance role.
- **Separate access doors.** `jenkins_admin_cidr` opens 8080 and 22 on the build box;
  `eks_public_access_cidrs` opens the Kubernetes API. They are separate variables so opening
  one never opens the other.
- **One NAT gateway.** Cheaper than one per Availability Zone, at the cost of a single egress
  path. Fine for a lab.
- **State locking without DynamoDB.** `use_lockfile` writes the lock next to the state
  object, so there is no extra table to create or pay for.

## Cost

None of this is free tier. The EKS control plane is $0.10 per cluster hour and the NAT
gateway about $0.045 per hour, so roughly $105 a month together before any node, whether or
not anything is running. On top of that come the three worker nodes, the Jenkins instance,
the EBS volume, and the VPC endpoint. Run `terraform destroy` when the lab is not in use, and
empty the ECR repository first, because it refuses to delete a repository that still holds
images.

Keep `kubernetes_version` on a version that is still in standard support. Once a version
passes its standard support end date, the cluster bills at the extended support rate.

## Files

```
main.tf        modules wired together
variables.tf   inputs
outputs.tf     values printed after apply
provider.tf    provider and version constraints
backend.tf     S3 state and locking
models/vpc     network
models/server  Jenkins instance and its IAM
models/eks     cluster, node group, add-ons, IAM roles
models/ecr     image repository
```
