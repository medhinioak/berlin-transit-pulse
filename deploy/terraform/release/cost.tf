# Cost allocation tags: lets Cost Explorer and the bill split costs by Project and Stack (#21).
# A key can only be activated once AWS has seen it on a resource (usually within 24 h of the
# first tagged resource); before that the apply fails. Costs are grouped from activation
# onwards, not backdated. Destroying these resources deactivates the keys.
resource "aws_ce_cost_allocation_tag" "this" {
  for_each = toset(["Project", "Stack"])

  tag_key = each.key
  status  = "Active"
}
