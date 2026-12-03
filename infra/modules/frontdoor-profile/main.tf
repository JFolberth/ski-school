resource "azapi_resource" "this" {
  type      = "Microsoft.Cdn/profiles@2026-10-01"
  name      = var.name
  parent_id = var.resource_group_id
  location  = "global"

  body = {
    sku = {
      name = var.sku_name
    }
    properties = {
      # Required privacy guardrail; never log full request/origin URLs or client/socket IPs.
      # https://learn.microsoft.com/en-us/azure/templates/microsoft.cdn/2026-10-01/profiles#profilescrubbingrules
      logScrubbing = {
        state = "Enabled"
        scrubbingRules = [
          for match_variable in ["RequestUri", "RequestIPAddress"] : {
            matchVariable         = match_variable
            selectorMatchOperator = "EqualsAny"
            state                 = "Enabled"
          }
        ]
      }
      originResponseTimeoutSeconds = var.origin_response_timeout_seconds
    }
  }
}
