// Postgres, in the size Azure for Students gives free for 12 months (750 hours a
// month, 32 GB). It answers the office's address and nobody else, encrypted only.
param location string
param name string
@secure()
param password string
param officeIp string

resource server 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' = {
  name: name
  location: location
  sku: { name: 'Standard_B1ms', tier: 'Burstable' }
  properties: {
    version: '15'
    createMode: 'Default'
    administratorLogin: 'sparrow'
    administratorLoginPassword: empty(password) ? null : password
    storage: { storageSizeGB: 32, autoGrow: 'Disabled' }
    backup: { backupRetentionDays: 7, geoRedundantBackup: 'Disabled' }
    highAvailability: { mode: 'Disabled' }
    authConfig: { passwordAuth: 'Enabled', activeDirectoryAuth: 'Disabled' }
  }
}
resource sparrow 'Microsoft.DBforPostgreSQL/flexibleServers/databases@2024-08-01' = {
  parent: server
  name: 'sparrow'
}
resource office 'Microsoft.DBforPostgreSQL/flexibleServers/firewallRules@2024-08-01' = {
  parent: server
  name: 'office'
  properties: { startIpAddress: officeIp, endIpAddress: officeIp }
  dependsOn: [sparrow]
}

output host string = server.properties.fullyQualifiedDomainName
