// The office: one machine that sleeps when nobody builds. From outside it answers
// SSH from one address, and 443, where Caddy lets rooms reach the gateway and
// nothing else (deploy/setup-rooms.sh). The website comes through the Cloudflare
// Tunnel, which needs no open port.
param location string
param name string
param vmSize string
param myIp string
param sshKey string
param admin string = 'azureuser'
param dnsLabel string
param selfOffRole string
param frontDoorRole string
param frontDoorPrincipal string

resource guard 'Microsoft.Network/networkSecurityGroups@2024-05-01' = {
  name: '${name}-nsg'
  location: location
  properties: {
    securityRules: [
      {
        name: 'ssh-from-me'
        properties: {
          priority: 100
          direction: 'Inbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefix: '${myIp}/32'
          sourcePortRange: '*'
          destinationAddressPrefix: '*'
          destinationPortRange: '22'
        }
      }
      {
        // Everywhere: rooms have no fixed address, and the certificate is checked
        // from anywhere. Each request needs a room's signed, short-lived token.
        name: 'rooms-to-gateway'
        properties: {
          priority: 110
          direction: 'Inbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefix: 'Internet'
          sourcePortRange: '*'
          destinationAddressPrefix: '*'
          destinationPortRange: '443'
        }
      }
    ]
  }
}

resource network 'Microsoft.Network/virtualNetworks@2024-05-01' = {
  name: '${name}-net'
  location: location
  properties: {
    addressSpace: { addressPrefixes: ['10.20.0.0/24'] }
    subnets: [
      {
        name: 'office'
        properties: {
          addressPrefix: '10.20.0.0/27'
          networkSecurityGroup: { id: guard.id }
        }
      }
    ]
  }
}

// Fixed: rooms and the database answer this address only.
resource address 'Microsoft.Network/publicIPAddresses@2024-05-01' = {
  name: '${name}-ip'
  location: location
  sku: { name: 'Standard' }
  properties: {
    publicIPAllocationMethod: 'Static'
    dnsSettings: { domainNameLabel: dnsLabel }
  }
}

resource card 'Microsoft.Network/networkInterfaces@2024-05-01' = {
  name: '${name}-nic'
  location: location
  properties: {
    ipConfigurations: [
      {
        name: 'main'
        properties: {
          subnet: { id: network.properties.subnets[0].id }
          publicIPAddress: { id: address.id }
        }
      }
    ]
  }
}

resource vm 'Microsoft.Compute/virtualMachines@2024-07-01' = {
  name: name
  location: location
  identity: { type: 'SystemAssigned' }
  properties: {
    hardwareProfile: { vmSize: vmSize }
    securityProfile: {
      securityType: 'TrustedLaunch'
      uefiSettings: { secureBootEnabled: true, vTpmEnabled: true }
    }
    storageProfile: {
      imageReference: {
        publisher: 'Canonical'
        offer: 'ubuntu-24_04-lts'
        sku: 'server'
        version: 'latest'
      }
      osDisk: {
        createOption: 'FromImage'
        diskSizeGB: 32
        managedDisk: { storageAccountType: 'StandardSSD_LRS' }
        // Deleting the machine by accident must not delete people's sites.
        deleteOption: 'Detach'
      }
    }
    osProfile: {
      computerName: name
      adminUsername: admin
      linuxConfiguration: {
        disablePasswordAuthentication: true
        ssh: { publicKeys: [{ path: '/home/${admin}/.ssh/authorized_keys', keyData: sshKey }] }
      }
    }
    networkProfile: { networkInterfaces: [{ id: card.id }] }
  }
}

resource maySleep 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: vm
  name: guid(vm.id, selfOffRole)
  properties: {
    roleDefinitionId: selfOffRole
    principalId: vm.identity.principalId
    principalType: 'ServicePrincipal'
  }
}
resource mayWake 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(frontDoorPrincipal)) {
  scope: vm
  name: guid(vm.id, frontDoorRole, frontDoorPrincipal)
  properties: {
    roleDefinitionId: frontDoorRole
    principalId: frontDoorPrincipal
    principalType: 'ServicePrincipal'
  }
}

output vm string = vm.id
output principal string = vm.identity.principalId
output ip string = address.properties.ipAddress
output host string = address.properties.dnsSettings.fqdn
